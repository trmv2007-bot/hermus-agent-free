"""End-to-end contracts behind the ROVER control plane."""

from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from gateway.gateway import app


def test_single_control_room_replaces_the_jarvis_page():
    """The old Jarvis page is consolidated into the single Nexus control room."""
    text = TestClient(app).get("/control").text
    for banner in ("318 Test Suites Verified Passing", "Page scrape active", "Autonomy: 100%"):
        assert banner not in text
    assert "ROVER" in text
    # The visible product language is Rover: no legacy console branding.
    # The interaction layer survives as the asset contract below.
    assert "holo core" not in text.lower()
    # The Room is the one ask box (item 10); /control keeps the Rover identity
    # and speaks Rover in its own Goal input.
    assert "<title>Rover</title>" in text
    assert 'id="coreName">Rover</h1>' in text
    assert 'placeholder="What should Rover get done?"' in text
    assert 'href="/companion"' in text
    assert "/static/nexus.js" in text
    assert TestClient(app).get("/jarvis").status_code == 404


def test_jarvis_status_is_real_aggregate_and_secret_free():
    with TestClient(app) as client:
        response = client.get("/api/jarvis/status")
    assert response.status_code == 200
    body = response.json()
    assert body["gateway"]["reachable"] is True
    assert isinstance(body["gateway"]["uptime_seconds"], int)
    assert {"enabled", "started", "by_status"} <= body["queue"].keys()
    assert {"active_jobs", "active_runs", "tools", "agents", "artifacts"} <= body["counts"].keys()
    assert "telemetry" in body and "pid" in body["telemetry"]
    assert "keys" not in body
    assert "llm_keys" not in body


def test_navigator_rejects_non_http_and_private_targets():
    with TestClient(app) as client:
        for url in ("file:///etc/passwd", "http://127.0.0.1:8000/api/status"):
            response = client.post("/navigator/fetch", json={"url": url})
            assert response.status_code == 400
            assert response.json()["success"] is False


def test_cancel_unknown_run_is_honest():
    with TestClient(app) as client:
        response = client.post("/run/cancel/run_missing_for_jarvis")
    assert response.status_code == 404
    assert response.json()["cancelled"] is False


def test_cancel_active_run_reaches_backend():
    from core.run_events import run_bus

    run_id = "run_jarvis_cancel_contract"
    run_bus.start(run_id, label="test")
    try:
        with TestClient(app) as client:
            response = client.post(f"/run/cancel/{run_id}")
        assert response.status_code == 200
        assert response.json()["cancelled"] is True
        assert run_bus.is_cancelled(run_id) is True
    finally:
        run_bus.finish(run_id, "cancelled")


def test_queue_command_can_be_observed_and_result_render_contract(monkeypatch):
    class Agent:
        mode = SimpleNamespace(value="agent")
        mode_config = SimpleNamespace(name="Agent", description="test")
        model_name = "test/model"
        profile = ""
        project = "default"
        llm = SimpleNamespace(provider="test", _resolve_bundle=lambda: {"provider": "test"})

        def chat(self, text, **kwargs):
            return {"response": "real queue result: " + text, "steps": 1, "tool_calls": []}

    monkeypatch.setattr("gateway.gateway.get_agent_for_user", lambda *a, **k: Agent())
    with TestClient(app) as client:
        submitted = client.post(
            "/command",
            json={
                "text": "Hello Jarvis",
                "platform": "jarvis",
                "user_id": "smoke",
                "run_id": "run_jarvis_queue_smoke",
                "async": True,
                "stream": True,
            },
        )
        assert submitted.status_code == 200
        accepted = submitted.json()
        assert accepted["async"] is True and accepted["run_id"]
        job_id = accepted["job_id"]
        import time

        deadline = time.time() + 10
        status = None
        while time.time() < deadline:
            status = client.get(f"/jobs/{job_id}").json()
            if status.get("status") in {"succeeded", "failed", "cancelled"}:
                break
            time.sleep(0.05)
        assert status["status"] == "succeeded", status
        result = client.get(f"/jobs/{job_id}/result")
        assert result.status_code == 200
        assert "Hello Jarvis" in result.json()["result"]["response"]
        events = client.get(f"/jobs/{job_id}/events?follow=false").json()["events"]
        assert any(event["type"] == "run_finished" for event in events)


def test_control_room_javascript_parses_with_node():
    """The current Nexus asset must remain syntactically valid JavaScript."""
    import shutil
    import subprocess
    import tempfile

    if not shutil.which("node"):
        return
    script = Path("gateway/static/nexus.js").read_text(encoding="utf-8")
    with tempfile.TemporaryDirectory(prefix="rover-node-check-") as workdir:
        path = Path(workdir) / "nexus.js"
        path.write_text(script, encoding="utf-8", newline="\n")
        proc = subprocess.run(
            ["node", "--check", str(path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
    assert proc.returncode == 0, proc.stderr
