"""Pentest runs: a directory you can remove, a findings line you can take back.

The three security rows split three ways. A new run is one directory and its
metadata, so the inverse is a listing of the runs directory taken before the
call. A finding is one line appended to a file, so the inverse is that file's
prior bytes. A patch is only ever returned as text, so it is read-only and should
not be in the mutation inventory at all.
"""

from __future__ import annotations

import json

import pytest

from core import undo as undo_mod
from core.undo import UndoJournal, begin_tool, finish_tool


@pytest.fixture
def journal(tmp_path, monkeypatch):
    store = UndoJournal(tmp_path / "journal")
    monkeypatch.setattr(undo_mod, "_journal", store)
    return store


@pytest.fixture
def reports(tmp_path, monkeypatch):
    from pentest.reporting import report_manager

    runs = tmp_path / "pentest_runs"
    runs.mkdir()
    monkeypatch.setattr(report_manager, "runs_dir", runs)
    return report_manager


def test_a_new_run_is_removed_and_the_older_runs_are_kept(journal, reports):
    reports.create_run("https://example.test", "the-old-run")

    entry = begin_tool(journal, "pentest_create_run", {"target": "https://example.test", "run_name": "the-new-run"})
    reports.create_run("https://example.test", "the-new-run")
    finish_tool(journal, entry, {"run_name": "the-new-run"})

    assert entry.reversible is True
    assert (reports.runs_dir / "the-new-run" / "metadata.json").is_file()

    assert journal.undo(entry.id)["success"] is True

    assert not (reports.runs_dir / "the-new-run").exists(), "the run directory this call created is gone"
    assert (reports.runs_dir / "the-old-run" / "metadata.json").is_file(), "the older run was left alone"


def test_a_finding_is_removed_and_the_earlier_ones_stay(journal, reports):
    reports.create_run("https://example.test", "run-1")
    reports.add_finding("run-1", {"name": "an earlier finding", "type": "xss"})
    findings = reports.runs_dir / "run-1" / "findings.jsonl"
    prior = findings.read_bytes()

    entry = begin_tool(journal, "pentest_add_finding", {"run_name": "run-1", "finding": {"name": "the new one"}})
    reports.add_finding("run-1", {"name": "the new one", "type": "sqli"})
    finish_tool(journal, entry, {"success": True})

    assert entry.reversible is True
    assert findings.read_bytes() != prior

    assert journal.undo(entry.id)["success"] is True

    assert findings.read_bytes() == prior, "exactly the prior bytes are back"
    lines = [json.loads(line) for line in findings.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [line.get("name") for line in lines] == ["an earlier finding"]


def test_a_findings_file_edited_after_the_call_is_reported_not_overwritten(journal, reports):
    reports.create_run("https://example.test", "run-2")
    entry = begin_tool(journal, "pentest_add_finding", {"run_name": "run-2", "finding": {"name": "ours"}})
    reports.add_finding("run-2", {"name": "ours", "type": "xss"})
    finish_tool(journal, entry, {"success": True})
    findings = reports.runs_dir / "run-2" / "findings.jsonl"
    findings.write_text('{"name": "someone else wrote this"}\n', encoding="utf-8")

    result = journal.undo(entry.id)

    assert result["success"] is False
    assert "changed" in json.dumps(result).lower()
    assert "someone else wrote this" in findings.read_text(encoding="utf-8")


def test_a_generated_patch_is_not_a_mutation_at_all():
    from core.undo_inventory import INVENTORY, decision_for

    assert "pentest_generate_patch" not in INVENTORY
    assert decision_for("pentest_generate_patch", {}) is None
