"""Answer the acknowledgement gate the way a person does, for tests of what follows.

An acknowledgement belongs to one exact call: the gate refuses it, the person
sends the phrase, and the next identical call spends it. The gate itself is
covered by ``tests/test_acknowledgement.py`` and the ``test_undo_*`` suites.
Tests that exercise a loop *after* the person has said yes would otherwise have
to hand-build an accepted record for every coordinate the loop computes, so this
helper sits in the gate, sees the exact request the product raised, accepts it
with its exact phrase, and spends it. Nothing is skipped and nothing is
bypassed: the request, the phrase check, the one-use rule and the digest binding
all still run.
"""

from __future__ import annotations

from typing import Any


def accept_irreversible_calls(monkeypatch) -> None:
    """Make every irreversible call in this test run as if the person just accepted it."""
    from core.acknowledgement import get_acknowledgements
    from core.tool_registry import ToolRegistry

    store = get_acknowledgements()
    original = ToolRegistry._check_acknowledgement

    def gate(self, name: str, args: dict[str, Any]) -> tuple[dict | None, dict | None]:
        refusal, record = original(self, name, args)
        if not refusal or refusal.get("error") != "acknowledgement_required":
            return refusal, record
        request = refusal.get("acknowledgement") or {}
        accepted = store.accept(
            request.get("id", ""),
            request.get("phrase", ""),
            accepted_by="the person in this test",
            source="test",
        )
        if not accepted.get("success"):
            return refusal, record
        return None, store.consume(name, name, args)

    monkeypatch.setattr(ToolRegistry, "_check_acknowledgement", gate, raising=True)
