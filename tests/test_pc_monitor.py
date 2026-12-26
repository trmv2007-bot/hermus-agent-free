"""Persistent PC monitor: intent parsing, vision gating, alerts, lifecycle, routes."""

from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from core import presence_notify
from core.computer import monitor as monitor_mod
from core.computer.monitor import (
    PcMonitor,
    handle_monitor_intent,
    parse_monitor_intent,
    resume_monitor_if_active,
)
from gateway import routes_pc_monitor
from gateway.context import require_local_pointer


class FakeBridge:
    def __init__(self) -> None:
        self.states: list[dict] = []
        self.says: list[dict] = []
        self.snap: dict = {"say": None, "turn_active": False}

    def set_state(self, state, ttl_ms=None, rationale="", *, reveal=True):
        self.states.append({"state": state, "ttl_ms": ttl_ms, "rationale": rationale, "reveal": reveal})
        return dict(self.snap)

    def say(self, text, ttl_ms=None, *, source="api", title="", speak=False):
        self.says.append({"text": text, "ttl_ms": ttl_ms, "source": source, "title": title, "speak": speak})
        return dict(self.snap)

    def snapshot(self):
        return dict(self.snap)

    def hide(self):
        self.snap["say"] = None
        return dict(self.snap)


class FakeVision:
    def __init__(self, available: bool = True, replies=None) -> None:
        self._available = available
        self.replies = list(replies or [])
        self.calls = 0

    def available(self) -> bool:
        return self._available

    def describe(self, frame, prompt):
        self.calls += 1
        if self.replies:
            reply = self.replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply
        return {"available": True, "text": "An editor with main.py open."}


def frame(color):
    return Image.new("RGB", (24, 24), color)


def make_monitor(tmp_path, **over):
    published: list[tuple[str, dict]] = []
    kwargs = dict(
        sampler=lambda: None,
        vision=None,
        telemetry=lambda: {},
        window=lambda: {"ok": True, "title": "main.py - Editor", "hwnd": 1, "pid": 2},
        publish=lambda kind, data: published.append((kind, dict(data))),
        persist_path=tmp_path / "pc_monitor.json",
        sample_interval=0.02,
        telemetry_interval=5.0,
        alert_cooldown=120.0,
        vision_min_interval=8.0,
        vision_max_per_minute=6,
        vision_backoff=60.0,
    )
    kwargs.update(over)
    monitor = PcMonitor(**kwargs)
    return monitor, published


@pytest.fixture()
def fake_overlay(monkeypatch):
    bridge = FakeBridge()
    ensured: list[int] = []
    hidden: list[int] = []
    monkeypatch.setattr("presence_app.bridge.get_presence_bridge", lambda: bridge)
    monkeypatch.setattr(presence_notify, "ensure_overlay", lambda *a, **k: ensured.append(1) or {"ok": True})
    monkeypatch.setattr(presence_notify, "hide_overlay_if_idle", lambda **k: hidden.append(1) or bridge.hide())
    return bridge, ensured, hidden


# --------------------------------------------------------------------------- #
# intent parsing
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "text",
    [
        "monitor my pc",
        "Monitor my PC please",
        "can you monitor my pc?",
        "could you watch my screen",
        "keep an eye on my desktop",
        "keep watching my computer",
        "start monitoring",
        "Rover, monitor my pc",
        "hey rover watch my laptop",
        "please monitor the screen",
    ],
)
def test_start_requests_are_recognised(text):
    assert parse_monitor_intent(text) == "start", text


@pytest.mark.parametrize(
    "text",
    [
        "stop monitoring my pc",
        "stop monitoring",
        "quit watching my screen",
        "dont monitor my pc",
        "don't monitor my pc",
        "do not watch my desktop",
        "turn off monitoring",
        "no longer monitor my pc",
        "stop it",
        "disable watching",
    ],
)
def test_stop_requests_win_over_start_words(text):
    assert parse_monitor_intent(text) == "stop", text


@pytest.mark.parametrize(
    "text",
    [
        "are you monitoring my pc?",
        "are you watching my screen",
        "is rover monitoring my pc",
        "have you been watching my desktop",
        "why are you monitoring my pc",
        "monitoring status",
        "status of the monitor",
        "monitor on?",
    ],
)
def test_status_questions_are_recognised(text):
    assert parse_monitor_intent(text) == "status", text


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "hello there",
        "what is on my screen right now",
        "take a screenshot",
        "open the browser",
        "tell me a joke about computers",
        "task: buy milk",
        "monitor " * 40,
    ],
)
def test_ordinary_messages_are_not_monitor_commands(text):
    assert parse_monitor_intent(text) is None, text


# --------------------------------------------------------------------------- #
# handle_monitor_intent
# --------------------------------------------------------------------------- #
def _quiet_monitor(tmp_path, monkeypatch):
    monitor, published = make_monitor(tmp_path)
    monkeypatch.setattr(monitor, "_announce_started", lambda: None)
    monkeypatch.setattr(monitor, "_announce_stopped", lambda: None)
    monkeypatch.setattr(monitor_mod, "get_pc_monitor", lambda: monitor)
    return monitor, published


def test_handle_monitor_intent_starts_reports_flags_and_stops(tmp_path, monkeypatch):
    monitor, published = _quiet_monitor(tmp_path, monkeypatch)
    try:
        assert handle_monitor_intent("hello") is None

        first = handle_monitor_intent("monitor my pc")
        assert first["intent"] == "start" and first["active"] is True
        assert "Monitoring your PC now" in first["message"]

        again = handle_monitor_intent("monitor my pc")
        assert "already watching" in again["message"]

        status = handle_monitor_intent("are you monitoring my pc?")
        assert status["intent"] == "status" and status["active"] is True
        assert status["message"].startswith("Yes - I am watching your PC")

        stopped = handle_monitor_intent("stop monitoring my pc")
        assert stopped["intent"] == "stop" and stopped["active"] is False
        assert stopped["message"] == "Stopped monitoring your PC."

        stopped_again = handle_monitor_intent("stop monitoring")
        assert stopped_again["message"] == "Monitoring was not running."

        idle = handle_monitor_intent("are you watching my pc?")
        assert idle["message"].startswith("No - I am not monitoring your PC")
    finally:
        monitor.stop()
    assert [d["event"] for k, d in published if k == "pc_monitor"][:1] == ["started"]
    assert "stopped" in [d["event"] for k, d in published if k == "pc_monitor"]


def test_status_reports_the_last_observation(tmp_path, monkeypatch):
    monitor, _ = _quiet_monitor(tmp_path, monkeypatch)
    monitor._active = True
    monitor._last_observation = {"text": "A browser with the docs open.", "ts": "now", "diff": 0.5, "window": ""}
    try:
        status = handle_monitor_intent("are you monitoring my pc?")
        assert "Last thing I saw: A browser with the docs open." in status["message"]
    finally:
        monitor._active = False


# --------------------------------------------------------------------------- #
# vision gating on a real frame diff
# --------------------------------------------------------------------------- #
def test_a_changed_frame_is_described_once_and_an_unchanged_one_is_not(tmp_path):
    frames = [frame((10, 10, 10)), frame((10, 10, 10)), frame((250, 250, 250)), frame((200, 100, 100))]
    pos = {"i": 0}
    vision = FakeVision()
    monitor, published = make_monitor(
        tmp_path, sampler=lambda: frames[pos["i"]], vision=vision, change_threshold=0.02
    )

    first = monitor.tick(now=0.0)
    assert first["changed"] is True and first["observation"] is not None
    assert first["observation"]["text"] == "An editor with main.py open."
    assert first["observation"]["window"] == "main.py - Editor"
    assert vision.calls == 1

    pos["i"] = 1
    same = monitor.tick(now=1.0)  # identical frame inside the vision interval
    assert same["changed"] is False
    assert same["observation"] is None
    assert same["vision_gate"] in ("interval", "off")
    assert vision.calls == 1, "an unchanged screen never reaches the vision model"

    pos["i"] = 2
    too_soon = monitor.tick(now=2.0)  # changed, but inside the 8 s minimum interval
    assert too_soon["changed"] is True
    assert too_soon["observation"] is None
    assert too_soon["vision_gate"] == "interval"
    assert vision.calls == 1

    pos["i"] = 3
    later = monitor.tick(now=9.0)
    assert later["observation"] is not None
    assert vision.calls == 2

    observations = [d for k, d in published if k == "pc_monitor" and d.get("event") == "observation"]
    assert len(observations) == 2
    assert monitor.status()["vision_calls"] == 2
    assert monitor.status()["frames_changed"] == 3
    assert monitor.status()["vision_mode"] == "vision"


def test_vision_calls_are_capped_per_minute(tmp_path):
    colors = [(i * 9 % 255, 40, 80) for i in range(12)]
    pos = {"i": 0}

    def next_frame():
        pos["i"] += 1
        return frame(colors[pos["i"] % len(colors)])

    vision = FakeVision()
    monitor, _ = make_monitor(
        tmp_path, sampler=next_frame, vision=vision, change_threshold=0.0, vision_min_interval=0.0, vision_max_per_minute=2
    )
    assert monitor.tick(now=0.0)["observation"] is not None
    assert monitor.tick(now=1.0)["observation"] is not None
    gated = monitor.tick(now=2.0)
    assert gated["observation"] is None and gated["vision_gate"] == "rate"
    assert vision.calls == 2
    assert monitor.tick(now=70.0)["observation"] is not None, "the minute window rolls over"
    assert vision.calls == 3


def test_a_failed_vision_call_backs_off_and_recovers(tmp_path):
    pos = {"i": 0}

    def next_frame():
        pos["i"] += 1
        return frame((pos["i"] * 37 % 255, 0, 0))

    vision = FakeVision(replies=[{"available": False, "error": "ollama is not running"}])
    monitor, published = make_monitor(
        tmp_path, sampler=next_frame, vision=vision, change_threshold=0.0, vision_backoff=60.0
    )
    failed = monitor.tick(now=0.0)
    assert failed["observation"] is None
    status = monitor.status()
    assert status["vision_failures"] == 1
    assert "ollama is not running" in status["last_error"]
    assert "ollama is not running" in status["vision_note"]

    backed_off = monitor.tick(now=10.0)
    assert backed_off["vision_gate"] == "backoff"
    assert vision.calls == 1, "no vision call during the backoff window"

    recovered = monitor.tick(now=61.0)
    assert recovered["observation"] is not None
    assert monitor.status()["vision_failures"] == 1
    assert vision.calls == 2
    assert [d["event"] for k, d in published if k == "pc_monitor"][-1] == "observation"


def test_no_vision_model_means_telemetry_only_and_no_repeated_attempts(tmp_path):
    calls = {"n": 0}

    def sampler():
        calls["n"] += 1
        return frame((calls["n"] * 41 % 255, 10, 10))

    class Unavailable:
        def __init__(self):
            self.asked = 0

        def available(self):
            self.asked += 1
            return False

    vision = Unavailable()
    monitor, published = make_monitor(tmp_path, sampler=sampler, vision=vision, change_threshold=0.0, vision_backoff=60.0)
    first = monitor.tick(now=0.0)
    assert first["observation"] is None
    assert monitor.status()["vision_mode"] == "telemetry-only"
    assert "no local or cloud vision model" in monitor.status()["vision_note"]
    assert monitor.status()["vision_mode"] == "telemetry-only"
    vision.asked = 0
    monitor.tick(now=5.0)
    monitor.status()
    monitor.status()
    assert vision.asked == 0, "status never probes, and backoff skips the model"
    assert not [d for k, d in published if k == "pc_monitor" and d.get("event") == "observation"]


def test_a_vision_exception_is_swallowed_and_backs_off(tmp_path):
    pos = {"i": 0}

    def next_frame():
        pos["i"] += 1
        return frame((pos["i"] * 23 % 255, 90, 90))

    vision = FakeVision(replies=[RuntimeError("model timed out")])
    monitor, _ = make_monitor(tmp_path, sampler=next_frame, vision=vision, change_threshold=0.0)
    result = monitor.tick(now=0.0)
    assert result["observation"] is None
    assert monitor.status()["vision_failures"] == 1
    assert "RuntimeError" in monitor.status()["last_error"]
    assert monitor.tick(now=1.0)["vision_gate"] == "backoff"


def test_screen_text_that_mentions_trouble_adds_a_suggestion_but_never_acts(tmp_path):
    vision = FakeVision(replies=[{"available": True, "text": "An update dialog is open over the browser."}])
    monitor, published = make_monitor(tmp_path, sampler=lambda: frame((1, 2, 3)), vision=vision)
    result = monitor.tick(now=0.0)
    assert result["observation"] is not None
    suggestions = [d for k, d in published if k == "pc_monitor" and d.get("event") == "suggestion"]
    assert len(suggestions) == 1
    assert suggestions[0]["reason"] == "screen"
    assert "may need attention" in suggestions[0]["text"]
    status = monitor.status()
    assert len(status["suggestions"]) == 1
    # Asking again with the same suggestion does not duplicate it.
    monitor._add_suggestion(suggestions[0]["text"], reason="screen")
    assert len(monitor.status()["suggestions"]) == 1
    assert monitor.status()["alerts"] == [], "a suggestion is not an alert and nothing was clicked"


# --------------------------------------------------------------------------- #
# telemetry alerts
# --------------------------------------------------------------------------- #
def test_high_telemetry_raises_one_quiet_alert_per_cooldown(tmp_path, fake_overlay):
    bridge, ensured, hidden = fake_overlay
    sample = {"cpu_percent": 96.0, "memory_percent": 40.0, "disk_percent": 50.0}
    monitor, published = make_monitor(tmp_path, telemetry=lambda: dict(sample), telemetry_interval=5.0, alert_cooldown=120.0)
    monitor._active = True  # bubbles only show while the monitor is actually watching

    first = monitor.tick(now=0.0)
    assert first["telemetry"] is True
    assert len(first["alerts"]) == 1
    alert = first["alerts"][0]
    assert alert["metric"] == "cpu_percent" and alert["value"] == 96.0
    assert "CPU is at 96 percent" in alert["message"]
    assert bridge.says and bridge.says[0]["title"] == "Heads up"
    assert bridge.says[0]["speak"] is False, "monitor bubbles are never read aloud"
    assert [d["event"] for k, d in published if k == "pc_monitor"] == ["alert", "suggestion"]

    monitor.tick(now=6.0)
    assert len(monitor.status()["alerts"]) == 1, "the same spike inside the cooldown stays quiet"
    assert len(bridge.says) == 1

    again = monitor.tick(now=121.0)
    assert len(again["alerts"]) == 1, "after the cooldown it may flag again"
    assert len(monitor.status()["alerts"]) == 2

    sample["cpu_percent"] = 20.0
    monitor._last_alert_at.clear()
    calm = monitor.tick(now=250.0)
    assert calm["alerts"] == []


def test_telemetry_is_sampled_on_its_own_interval(tmp_path):
    counter = {"n": 0}

    def telemetry():
        counter["n"] += 1
        return {"cpu_percent": 10.0 + counter["n"]}

    monitor, _ = make_monitor(tmp_path, telemetry=telemetry, telemetry_interval=5.0)
    assert monitor.tick(now=0.0)["telemetry"] is True
    assert monitor.tick(now=1.0)["telemetry"] is False
    assert monitor.tick(now=5.0)["telemetry"] is True
    assert counter["n"] == 2
    assert monitor.status()["telemetry"]["cpu_percent"] == 12.0


def test_a_failing_telemetry_sampler_does_not_break_the_tick(tmp_path):
    def boom():
        raise RuntimeError("psutil missing")

    monitor, _ = make_monitor(tmp_path, telemetry=boom)
    result = monitor.tick(now=0.0)
    assert result["telemetry"] is False
    assert "telemetry failed" in monitor.status()["last_error"]


# --------------------------------------------------------------------------- #
# lifecycle, overlay and persistence
# --------------------------------------------------------------------------- #
def test_start_brings_the_overlay_up_in_watching_state_and_stop_sleeps_it(tmp_path, fake_overlay):
    bridge, ensured, hidden = fake_overlay
    monitor, published = make_monitor(tmp_path, telemetry=lambda: {})
    status = monitor.start()
    try:
        assert status["active"] is True
        assert not status.get("already")
        assert ensured == [1], "the overlay runtime is launched when allowed"
        state = bridge.states[0]
        assert state["state"] == "acting"
        assert state["rationale"] == "watching your PC"
        assert state["reveal"] is True
        say = bridge.says[0]
        assert say["title"] == "Monitoring"
        assert say["speak"] is False
        assert "Watching your PC" in say["text"]
        assert "screen and system health" in say["text"]
        started = [d for k, d in published if k == "pc_monitor" and d["event"] == "started"]
        assert len(started) == 1 and started[0]["active"] is True
        assert monitor.start()["already"] is True, "start is idempotent"
        assert monitor.status()["active"] is True
        assert monitor.status()["persist_path"].endswith("pc_monitor.json")
    finally:
        stopped = monitor.stop()
    assert stopped["was_active"] is True
    assert stopped["active"] is False
    assert hidden == [1], "stopping hides the overlay when nothing else needs it"
    events = [d["event"] for k, d in published if k == "pc_monitor"]
    assert events.count("started") == 1 and "stopped" in events
    saved = json.loads((tmp_path / "pc_monitor.json").read_text(encoding="utf-8"))
    assert saved["active"] is False


def test_shutdown_keeps_the_saved_active_flag_so_the_next_boot_resumes(tmp_path, fake_overlay, monkeypatch):
    bridge, ensured, hidden = fake_overlay
    monitor, published = make_monitor(tmp_path, telemetry=lambda: {})
    monkeypatch.setattr(monitor_mod, "get_pc_monitor", lambda: monitor)
    monitor.start()
    monitor.shutdown()
    assert monitor.status()["active"] is False
    assert hidden == [], "a gateway restart does not hide the overlay"
    saved = json.loads((tmp_path / "pc_monitor.json").read_text(encoding="utf-8"))
    assert saved["active"] is True, "the saved flag survives a clean shutdown"

    result = resume_monitor_if_active()
    try:
        assert result == {"resumed": True, "active": True}
        assert monitor.status()["active"] is True
        started = [d for k, d in published if k == "pc_monitor" and d["event"] == "started"]
        assert started[-1]["resumed"] is True
    finally:
        monitor.stop()
    assert resume_monitor_if_active() == {"resumed": False, "active": False}


def test_resume_does_nothing_when_the_saved_flag_is_false(tmp_path, fake_overlay, monkeypatch):
    monitor, _ = make_monitor(tmp_path, telemetry=lambda: {})
    monkeypatch.setattr(monitor_mod, "get_pc_monitor", lambda: monitor)
    (tmp_path / "pc_monitor.json").write_text(json.dumps({"active": False}), encoding="utf-8")
    assert resume_monitor_if_active() == {"resumed": False, "active": False}
    assert monitor.status()["active"] is False


def test_a_corrupt_state_file_is_ignored(tmp_path, fake_overlay):
    (tmp_path / "pc_monitor.json").write_text("{not json", encoding="utf-8")
    monitor, _ = make_monitor(tmp_path, telemetry=lambda: {})
    assert monitor.saved_state() == {}


# --------------------------------------------------------------------------- #
# routes
# --------------------------------------------------------------------------- #
def test_monitor_routes_report_and_control_the_singleton(tmp_path, monkeypatch):
    monitor, published = make_monitor(tmp_path, telemetry=lambda: {})
    monkeypatch.setattr(monitor, "_announce_started", lambda: None)
    monkeypatch.setattr(monitor, "_announce_stopped", lambda: None)
    monkeypatch.setattr(monitor_mod, "get_pc_monitor", lambda: monitor)

    app = FastAPI()
    app.include_router(routes_pc_monitor.router)
    app.dependency_overrides[require_local_pointer] = lambda: None
    with TestClient(app) as client:
        idle = client.get("/computer/monitor/status")
        assert idle.status_code == 200
        assert idle.json()["ok"] is True and idle.json()["active"] is False

        started = client.post("/computer/monitor/start")
        try:
            assert started.status_code == 200, started.text
            body = started.json()
            assert body["ok"] is True and body["active"] is True
            assert "intent" not in body
            assert "Monitoring your PC now" in body["message"]
            assert client.get("/computer/monitor/status").json()["active"] is True
        finally:
            stopped = client.post("/computer/monitor/stop")
        assert stopped.status_code == 200
        assert stopped.json()["active"] is False
        assert "intent" not in stopped.json()
        assert client.get("/computer/monitor/status").json()["active"] is False


def test_monitor_routes_keep_the_local_peer_guard():
    app = FastAPI()
    app.include_router(routes_pc_monitor.router)
    with TestClient(app, client=("203.0.113.9", 4444)) as client:
        assert client.post("/computer/monitor/start").status_code in (401, 403)
        assert client.get("/computer/monitor/status").status_code in (401, 403)


def test_only_local_vision_models_are_offered(monkeypatch):
    import tools.vision as vision_mod

    class FakeGateway:
        def vision_models(self):
            return ["llava:7b", "qwen2.5vl:7b", "nomic-embed-text", "llama3.1:8b", "ovh/Qwen2.5-VL-72B-Instruct"]

    monkeypatch.setattr(vision_mod, "get_model_gateway", lambda: FakeGateway())
    assert vision_mod.local_vision_models() == ["llava:7b", "qwen2.5vl:7b"]

    def boom():
        raise RuntimeError("no gateway")

    monkeypatch.setattr(vision_mod, "get_model_gateway", boom)
    assert vision_mod.local_vision_models() == []


def test_local_vision_seam_uses_only_a_local_ollama_model(monkeypatch):
    import tools.vision as vision_mod
    from core.computer import video_analyzer

    seen = {}

    class FakeModel:
        def __init__(self, model=None, provider=None):
            seen["model"] = model
            seen["provider"] = provider

    monkeypatch.setattr(vision_mod, "local_vision_models", lambda: ["llava:7b"])
    monkeypatch.setattr(video_analyzer, "OllamaVisionModel", FakeModel)
    seam = monitor_mod._LocalVision()
    assert seam.available() is True
    assert seen == {"model": "llava:7b", "provider": "ollama"}
    assert isinstance(seam._model, FakeModel)

    monkeypatch.setattr(vision_mod, "local_vision_models", lambda: [])
    monkeypatch.setattr(monitor_mod, "_cloud_vision_target", lambda: "")
    empty = monitor_mod._LocalVision()
    assert empty.available() is False
    assert empty._model is None
    assert empty.mode == "telemetry-only"


def test_ollama_vision_model_closes_its_temp_file_before_reading(monkeypatch):
    import os

    import tools.vision as vision_mod
    from core.computer.video_analyzer import OllamaVisionModel

    seen = {}

    def fake_analyze(path, prompt="", model=None, provider=None):
        with open(path, "rb") as handle:
            data = handle.read()
        seen["magic"] = data[:2]
        seen["size"] = len(data)
        seen["path"] = path
        return {"success": True, "description": "a blue square"}

    monkeypatch.setattr(vision_mod, "vision_analyze", fake_analyze)
    result = OllamaVisionModel("llava:7b", provider="ollama")(frame((30, 60, 120)), "what is this?")
    assert result["success"] is True
    assert seen["magic"] == b"\xff\xd8", "the vision tool could reopen and read the JPEG"
    assert seen["size"] > 0
    assert not os.path.exists(seen["path"]), "the temp file is removed after the call"


def test_no_local_model_falls_back_to_the_configured_vision_model(monkeypatch):
    import tools.vision as vision_mod
    from core.computer import video_analyzer

    seen = {}

    class FakeModel:
        def __init__(self, model=None, provider=None):
            seen["model"] = model
            seen["provider"] = provider

    monkeypatch.setattr(vision_mod, "local_vision_models", lambda: [])
    monkeypatch.setattr(monitor_mod, "_cloud_vision_target", lambda: "ovh/Qwen2.5-VL-72B-Instruct")
    monkeypatch.setattr(video_analyzer, "OllamaVisionModel", FakeModel)
    seam = monitor_mod._ScreenVision()
    assert seam.available() is True
    assert seam.mode == "cloud-vision"
    assert seam.target == "ovh/Qwen2.5-VL-72B-Instruct"
    assert seen == {"model": "ovh/Qwen2.5-VL-72B-Instruct", "provider": None}

    blocked = monitor_mod._ScreenVision(allow_cloud=False)
    assert blocked.available() is False
    assert blocked.mode == "telemetry-only"


def test_cloud_vision_models_uses_only_vision_yes_rows(monkeypatch):
    import tools.vision as vision_mod

    class FakeGateway:
        def catalog(self, *, probe=False, refresh=False):
            assert probe is False
            return {
                "models": [
                    {"ref": "ovh/Some-Text-Model", "provider": "ovh", "capabilities": {"vision": "no"}},
                    {"ref": "ovh/Dead-Vision", "provider": "ovh", "reachable": False, "capabilities": {"vision": "yes"}},
                    {"ref": "ovh/Qwen2.5-VL-72B-Instruct", "provider": "ovh", "source": "live", "capabilities": {"vision": "yes"}},
                    {"ref": "llava:7b", "provider": "ollama", "source": "live", "capabilities": {"vision": "yes"}},
                ]
            }

    monkeypatch.setattr(vision_mod, "get_model_gateway", lambda: FakeGateway())
    rows = vision_mod.cloud_vision_models()
    assert [row["ref"] for row in rows] == ["llava:7b", "ovh/Qwen2.5-VL-72B-Instruct"]


def test_vision_prompt_carries_window_process_health_and_previous_observation(tmp_path):
    prompts = []

    class RecordingVision(FakeVision):
        def describe(self, frame, prompt):
            prompts.append(prompt)
            return super().describe(frame, prompt)

    frames = [frame((10, 10, 10)), frame((250, 250, 250))]
    pos = {"i": 0}
    monitor, _published = make_monitor(
        tmp_path,
        sampler=lambda: frames[pos["i"]],
        vision=RecordingVision(),
        telemetry=lambda: {"cpu_percent": 37.0, "memory_percent": 61.0, "disk_percent": 82.0},
        window=lambda: {"ok": True, "title": "main.py - Editor", "hwnd": 1, "pid": 2, "process": "Code.exe"},
        change_threshold=0.02,
    )
    monitor.tick(now=0.0)
    assert len(prompts) == 1
    first = prompts[0]
    assert "Foreground window: Code.exe - main.py - Editor" in first
    assert "CPU 37%" in first and "memory 61%" in first and "disk 82%" in first

    pos["i"] = 1
    monitor.tick(now=20.0)
    assert len(prompts) == 2
    assert "Previous observation: An editor with main.py open." in prompts[1]

    status = monitor.status()
    obs = status["last_observation"]
    assert obs["process"] == "Code.exe"
    assert obs["window"] == "main.py - Editor"
    assert "vision_target" in status and "awareness" in status


def test_a_rate_limited_vision_call_pauses_for_five_minutes(tmp_path):
    pos = {"i": 0}

    def next_frame():
        pos["i"] += 1
        return frame((pos["i"] * 53 % 255, 20, 20))

    vision = FakeVision(
        replies=[
            {"available": False, "error": "vision request failed (ovh/Qwen2.5-VL-72B-Instruct): API rate limit exceeded"},
            {"available": True, "text": "A terminal with a failing test."},
        ]
    )
    monitor, _published = make_monitor(
        tmp_path, sampler=next_frame, vision=vision, change_threshold=0.0, vision_backoff=60.0
    )
    assert monitor.tick(now=0.0)["observation"] is None
    assert "rate limit" in monitor.status()["vision_note"]
    assert monitor.tick(now=120.0)["vision_gate"] == "backoff", "60s is not enough after a 429"
    assert vision.calls == 1
    recovered = monitor.tick(now=301.0)
    assert recovered["observation"] is not None
    assert vision.calls == 2


def test_a_second_start_during_startup_returns_already(tmp_path, fake_overlay):
    monitor, _ = make_monitor(tmp_path, telemetry=lambda: {})
    monitor._starting = True
    result = monitor.start()
    assert result.get("already") is True
    assert monitor.status()["active"] is False
    monitor._starting = False


def test_resumed_start_skips_first_frame_diff_and_keeps_alert_cooldown(tmp_path, fake_overlay):
    import time

    bridge, ensured, hidden = fake_overlay
    now = {"t": 1000.0}
    counter = {"n": 0, "move": False}

    def grab():
        if counter["move"]:
            counter["n"] += 1
        return frame((counter["n"] * 40 % 255, 0, 0))

    vision = FakeVision(replies=[{"available": True, "text": "An editor."}])
    (tmp_path / "pc_monitor.json").write_text(
        json.dumps({"active": True, "alert_cooldowns": {"cpu_percent": 100.0}}), encoding="utf-8"
    )
    monitor, published = make_monitor(
        tmp_path,
        sampler=grab,
        vision=vision,
        telemetry=lambda: {"cpu_percent": 96.0},
        clock=lambda: now["t"],
        change_threshold=0.01,
        alert_cooldown=120.0,
        sample_interval=0.05,
    )
    monitor.start(resumed=True)
    time.sleep(0.2)
    monitor.stop()
    events = [d for k, d in published if k == "pc_monitor"]
    assert vision.calls == 0, "the first frame after a resume only sets the baseline"
    assert [d for d in events if d.get("event") == "alert"] == [], "the alert cooldown survives the restart"
    assert [d for d in events if d.get("event") == "started"][-1]["resumed"] is True
    assert ensured, "the overlay is brought back after a restart"
    assert bridge.says == [], "resume does not speak the start line again"

    counter["move"] = True
    now["t"] = 1150.0
    changed = monitor.tick(now=now["t"])
    assert changed["changed"] is True and changed["observation"] is not None and vision.calls == 1
    assert len(changed["alerts"]) == 1, "after the cooldown the spike may be flagged again"
