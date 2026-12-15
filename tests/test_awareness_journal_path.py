"""The activity journal belongs under the data directory, never under the cwd.

``data/awareness/journal.jsonl`` was a relative default, so the journal grew in
whatever folder the product was started from. Two consequences, both real: a
person who ran ``rover`` from a project folder found an ``awareness`` folder in
it, and any test process started from the checkout left the file in the checkout
- which is what the checkout-purity test caught, order-dependently, in CI.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.awareness.journal import AwarenessJournal  # noqa: E402


def test_the_default_journal_lives_under_the_data_directory(tmp_path, monkeypatch):
    monkeypatch.delenv("ROVER_AWARENESS_JOURNAL", raising=False)
    monkeypatch.setenv("ROVER_DATA_DIR", str(tmp_path / "data"))
    # A working directory that is not the data directory: the old default wrote here.
    monkeypatch.chdir(tmp_path)

    journal = AwarenessJournal()

    assert journal.path == tmp_path / "data" / "awareness" / "journal.jsonl"
    journal.record("focus", {"app": "notes"})
    assert journal.path.is_file()
    assert not (tmp_path / "awareness").exists(), "the journal followed the working directory"


def test_an_explicit_path_or_override_still_wins(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    explicit = tmp_path / "elsewhere" / "journal.jsonl"
    assert AwarenessJournal(str(explicit)).path == explicit

    monkeypatch.setenv("ROVER_AWARENESS_JOURNAL", str(tmp_path / "from-env.jsonl"))
    assert AwarenessJournal().path == tmp_path / "from-env.jsonl"
    assert os.environ["ROVER_AWARENESS_JOURNAL"].endswith("from-env.jsonl")
