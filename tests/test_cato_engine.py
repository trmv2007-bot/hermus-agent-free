from core.cato_engine import CatoEngine, Intent


def test_engine_rejects_empty_intent():
    result = CatoEngine().submit(Intent(text="   "))
    assert result["accepted"] is False
    assert result["status"] == "rejected"


def test_engine_snapshot_has_backend_sections():
    snapshot = CatoEngine().snapshot()
    assert {"presence", "execution", "agents", "health"} <= set(snapshot)
    assert {"runs", "queue", "active", "recent"} <= set(snapshot["execution"])
