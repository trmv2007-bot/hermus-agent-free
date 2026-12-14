"""The coalescing boundary: what a project transition may defer, and what it may not.

Presence is written on the publisher's thread once per bus event, which made the
room slow while it worked (RIS-208). The fix lets *in-turn* churn land a beat
late; these tests pin the exact boundary: two transitions inside one window, a
transition after a flush, and a window where nothing happened.
"""

from __future__ import annotations

import json
import time

from core.presence import PresenceManager


def _stored(path):
    return json.loads(path.read_text(encoding="utf-8"))["presence"]


def _on_disk(path):
    try:
        return _stored(path)["state"]
    except FileNotFoundError:
        return None


def test_two_transitions_in_one_window_land_together(tmp_path):
    path = tmp_path / "presence.json"
    manager = PresenceManager(path)
    manager.set_state("idle")
    started = time.perf_counter()
    for detail in ("step one", "step two"):
        manager.set_state("working", detail=detail, coalesce=True)
    in_memory = manager.snapshot()["presence"]
    assert in_memory["state"] == "working" and in_memory["detail"] == "step two"
    # Nothing was written per event: the whole window costs no more than the
    # deferred write, so two events cannot cost two file rewrites.
    assert time.perf_counter() - started < manager.COALESCE_SECONDS
    manager.flush()
    stored = _stored(path)
    assert stored["state"] == "working" and stored["detail"] == "step two"


def test_a_transition_after_a_flush_is_written_again(tmp_path):
    path = tmp_path / "presence.json"
    manager = PresenceManager(path)
    manager.set_state("working", detail="first", coalesce=True)
    manager.flush()
    assert _on_disk(path) == "working"
    manager.set_state("working", detail="second", coalesce=True)
    manager.flush()
    stored = _stored(path)
    assert stored["detail"] == "second", "a flush after the window must carry the newest state"


def test_an_empty_window_writes_nothing(tmp_path):
    path = tmp_path / "presence.json"
    manager = PresenceManager(path)
    manager.set_state("idle")
    manager.set_state("working", detail="only", coalesce=True)
    manager.flush()
    marker = path.stat().st_mtime_ns
    time.sleep(manager.COALESCE_SECONDS * 1.5)
    # The flusher found nothing dirty and stopped instead of rewriting forever.
    assert path.stat().st_mtime_ns == marker
    manager.flush()
    assert path.stat().st_mtime_ns == marker


def test_settled_states_are_never_deferred(tmp_path):
    path = tmp_path / "presence.json"
    manager = PresenceManager(path)
    for state in ("idle", "error", "waiting_approval", "sleeping", "offline"):
        manager.set_state(state, coalesce=True)
        assert _on_disk(path) == state, f"{state} must be durable before set_state returns"


def test_a_deferred_window_still_catches_up_on_its_own(tmp_path):
    path = tmp_path / "presence.json"
    manager = PresenceManager(path)
    manager.set_state("thinking", coalesce=True)
    deadline = time.monotonic() + manager.COALESCE_SECONDS * 8
    while time.monotonic() < deadline and _on_disk(path) != "thinking":
        time.sleep(0.02)
    assert _on_disk(path) == "thinking", "no flush() call should be needed for a transient state"


def test_shutdown_writes_what_the_window_held(tmp_path):
    path = tmp_path / "presence.json"
    manager = PresenceManager(path)
    manager.set_state("verifying", detail="last thing before exit", coalesce=True)
    manager.shutdown()
    stored = _stored(path)
    assert stored["state"] == "verifying" and stored["detail"] == "last thing before exit"
