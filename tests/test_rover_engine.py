from core.rover_engine import RoverEngine, Intent


def test_engine_rejects_empty_intent():
    result = RoverEngine().submit(Intent(text="   "))
    assert result["accepted"] is False
    assert result["status"] == "rejected"


def test_engine_snapshot_has_backend_sections():
    snapshot = RoverEngine().snapshot()
    assert {"presence", "execution", "agents", "health"} <= set(snapshot)
    assert {"runs", "queue", "active", "recent"} <= set(snapshot["execution"])
