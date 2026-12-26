"""Dashboard bus mirroring (#5).

Queue job lifecycle events and computer-task lifecycle events are written to
the canonical EventBus by their own producers. These tests pin the second hop:
the same transition is mirrored onto the dashboard bus (Control Room telemetry
feed + Room rail) without canonicalizing a second time, keeping the producer's
event id and timestamp so both sockets dedupe the same event.
"""

from __future__ import annotations

import types

import pytest

import core.dashboard_events as dash
from core.computer import events as computer_events
from gateway import queue as queue_mod


@pytest.fixture(autouse=True)
def _restore_dashboard_ring():
    bus = dash.dashboard_event_bus
    saved = list(bus._events)
    yield
    with bus._lock:
        bus._events.clear()
        bus._events.extend(saved)


def test_mirror_keeps_producer_identity_and_skips_canonicalize(monkeypatch):
    calls = []
    monkeypatch.setattr(dash, "_canonicalize", lambda t, d: calls.append((t, d)))
    bus = dash.DashboardEventBus()
    seen = []
    unsubscribe = bus.subscribe(seen.append)
    event = bus.mirror(
        "task_paused",
        {"task_id": "t1", "state": "paused"},
        event_id="evt-1",
        ts="2026-01-01T00:00:00+00:00",
    )
    unsubscribe()
    assert event == {
        "id": "evt-1",
        "type": "task_paused",
        "ts": "2026-01-01T00:00:00+00:00",
        "data": {"task_id": "t1", "state": "paused"},
    }
    assert seen == [event]
    assert bus.recent(5) == [event]
    assert calls == [], "mirror must not write a second canonical envelope"
    # publish() still canonicalizes and generates its own id.
    published = bus.publish("session_started", {"run_id": "r1"})
    assert published["id"] != "evt-1"
    assert [c[0] for c in calls] == ["session_started"]


def test_queue_lifecycle_is_mirrored_onto_dashboard_bus(monkeypatch):
    calls = []
    monkeypatch.setattr(dash, "_canonicalize", lambda t, d: calls.append((t, d)))
    job = types.SimpleNamespace(
        id="job-42",
        run_id="run-7",
        kind="agent",
        attempt=2,
        max_attempts=3,
        session_key="s1",
        status="failed",
        payload={"mission_id": "m-9"},
        mission_id=None,
    )
    queue_mod._emit_lifecycle_event(
        job, "job.failed", status="failed", error="boom", extra={"duration_ms": 12}
    )
    mirrored = [e for e in dash.dashboard_event_bus.recent(50) if e["data"].get("job_id") == "job-42"]
    assert mirrored, "queue lifecycle event missing from the dashboard bus"
    event = mirrored[0]
    assert event["type"] == "job.failed"
    data = event["data"]
    assert data["status"] == "failed"
    assert data["run_id"] == "run-7"
    assert data["mission_id"] == "m-9"
    assert data["kind"] == "agent"
    assert data["attempt"] == 2 and data["max_attempts"] == 3
    assert data["session_key"] == "s1"
    assert data["error"] == "boom"
    assert data["duration_ms"] == 12
    assert calls == [], "the queue already canonicalized; the mirror must not"


def test_computer_lifecycle_is_mirrored_with_its_own_id(monkeypatch):
    calls = []
    monkeypatch.setattr(dash, "_canonicalize", lambda t, d: calls.append((t, d)))
    event = computer_events.publish(
        "task_paused", {"task_id": "t-9", "state": "paused", "reason": "user"}
    )
    assert event["type"] == "task_paused", "lifecycle names are first-class, not custom: prefixed"
    mirrored = [e for e in dash.dashboard_event_bus.recent(50) if e["id"] == event["id"]]
    assert mirrored == [
        {
            "id": event["id"],
            "type": "task_paused",
            "ts": event["ts"],
            "data": {"task_id": "t-9", "state": "paused", "reason": "user"},
        }
    ]
    assert calls == []
    # High-rate machine telemetry stays off the dashboard bus.
    before = len(dash.dashboard_event_bus.recent(300))
    computer_events.publish("screen_event", {"task_id": "t-9", "screen": "x"})
    assert len(dash.dashboard_event_bus.recent(300)) == before


def test_task_control_lifecycle_names_are_first_class_event_types():
    for name in (
        "task_pause_requested",
        "task_paused",
        "task_resumed",
        "task_cancel_requested",
        "task_cancelled",
        "emergency_stop_released",
    ):
        assert name in computer_events._EVENT_TYPES
        assert name in computer_events._DASHBOARD_MIRRORED_TYPES