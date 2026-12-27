"""Presence changes reach the dashboard event bus (the Room's live socket).

Before: core.presence._emit published presence.changed only on the canonical
EventBus, while the dashboard WebSocket (/dashboard/events) reads its own
DashboardEventBus - so the Room's NOW line never heard a presence change live
and fell back to raw job kinds. After: every presence.changed is mirrored onto
the dashboard bus with the redacted presence data and the canonical event's id
and timestamp; other presence kinds stay canonical-only, and a dashboard
failure never breaks a turn.
"""

from __future__ import annotations

import pytest

import core.dashboard_events as dash
from core.presence import PresenceManager


@pytest.fixture(autouse=True)
def _restore_dashboard_ring():
    bus = dash.dashboard_event_bus
    saved = list(bus._events)
    yield
    with bus._lock:
        bus._events.clear()
        bus._events.extend(saved)


def test_presence_change_is_mirrored_to_the_dashboard_bus(tmp_path):
    bus = dash.dashboard_event_bus
    manager = PresenceManager(tmp_path / "presence.json")
    seen = []
    unsubscribe = bus.subscribe(seen.append)
    try:
        manager.activity("working", detail="working \u00b7 browser_navigate", goal="open notepad")
        manager.activity("verifying", detail="checking the result", goal="open notepad")
        manager.finish_turn(goal="open notepad", response="done")
        manager.record_moment("note", "a moment that is not a presence change")
    finally:
        unsubscribe()

    changed = [e for e in seen if e.get("type") == "presence.changed"]
    assert len(changed) == 3, "every presence change (working, verifying, finish) is mirrored"
    first = changed[0]
    assert first["id"] and first["ts"], "the mirrored event is a normal dashboard event"
    assert first["data"]["state"] == "working"
    assert first["data"]["detail"] == "working \u00b7 browser_navigate"
    assert first["data"]["active_goal"] == "open notepad"
    assert first["data"]["last_goal"] == "open notepad"

    second = changed[1]
    assert second["data"]["state"] == "verifying"
    assert second["data"]["detail"] == "checking the result"
    assert second["data"]["active_goal"] == "open notepad"

    last = changed[2]
    assert last["data"]["state"] in {"idle", "working"}, "the finished turn is mirrored too"
    assert not last["data"].get("active_goal"), "the finished turn clears the active goal"

    assert not [e for e in seen if e.get("type") == "presence.moment"], "only presence.changed is mirrored"
    ids = [e["id"] for e in changed]
    assert len(set(ids)) == len(ids), "each mirrored change carries its own event id"
    ring = [e for e in bus.recent(100) if e.get("type") == "presence.changed"]
    assert [e["id"] for e in ring][:3] == list(reversed(ids)), "the dashboard ring holds the same events"


def test_mirror_keeps_the_canonical_envelope_identity(tmp_path):
    """event_id / timestamp come from the canonical envelope, not a fresh id."""
    from core import contracts as contracts_pkg  # noqa: F401  (ensures package import path)
    from core.contracts import EventEnvelope

    manager = PresenceManager(tmp_path / "presence.json")
    envelopes = []
    import core.events as events_mod

    real_publish = events_mod.EventBus.publish

    def spy(self, env, *args, **kwargs):
        envelopes.append(env)
        return real_publish(self, env, *args, **kwargs)

    seen = []
    unsubscribe = dash.dashboard_event_bus.subscribe(seen.append)
    mp = pytest.MonkeyPatch()
    mp.setattr(events_mod.EventBus, "publish", spy)
    try:
        manager.activity("working", detail="working - shell", goal="run the build")
    finally:
        mp.undo()
        unsubscribe()

    canonical = [e for e in envelopes if isinstance(e, EventEnvelope) and e.type == "presence.changed"]
    mirrored = [e for e in seen if e.get("type") == "presence.changed"]
    assert canonical and mirrored
    assert mirrored[-1]["id"] == canonical[-1].event_id
    assert mirrored[-1]["ts"] == canonical[-1].timestamp
    assert mirrored[-1]["data"]["detail"] == "working - shell"


def test_a_dashboard_mirror_failure_never_breaks_a_presence_change(tmp_path, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("dashboard bus down")

    monkeypatch.setattr(dash.dashboard_event_bus, "mirror", boom)
    manager = PresenceManager(tmp_path / "presence.json")
    result = manager.activity("working", detail="working \u00b7 read_file", goal="read notes.md")
    assert result["state"] == "working"
    assert result["active_goal"] == "read notes.md"
