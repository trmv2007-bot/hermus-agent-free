"""Presence notices: short spoken summaries, bubble titles, overlay lifecycle."""

from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from core import presence_notify
from gateway import routes_presence_overlay
from presence_app import geometry
from presence_app.bridge import PresenceBridge, PresencePayloadError, reset_presence_bridge


class FakeBridge:
    def __init__(self) -> None:
        self.states: list[dict] = []
        self.says: list[dict] = []
        self.hides = 0
        self.snap: dict = {"say": None, "turn_active": False}

    def set_state(self, state, ttl_ms=None, rationale="", *, reveal=True):
        self.states.append({"state": state, "ttl_ms": ttl_ms, "rationale": rationale, "reveal": reveal})
        return dict(self.snap)

    def say(self, text, ttl_ms=None, *, source="api", title="", speak=False):
        self.says.append({"text": text, "ttl_ms": ttl_ms, "source": source, "title": title, "speak": speak})
        self.snap["say"] = {"text": text, "title": title, "speak": speak}
        return dict(self.snap)

    def snapshot(self):
        return dict(self.snap)

    def hide(self):
        self.hides += 1
        self.snap["say"] = None
        return dict(self.snap)


def _wire(monkeypatch, bridge=None, *, staying=False):
    bridge = bridge or FakeBridge()
    events: list[tuple[str, dict]] = []
    ensured: list[int] = []
    hidden: list[float] = []
    monkeypatch.setattr("presence_app.bridge.get_presence_bridge", lambda: bridge)
    monkeypatch.setattr(presence_notify, "overlay_should_stay", lambda: staying)
    monkeypatch.setattr(presence_notify, "ensure_overlay", lambda *a, **k: ensured.append(1) or {"ok": True})
    monkeypatch.setattr(presence_notify, "_schedule_hide", lambda delay: hidden.append(delay))
    monkeypatch.setattr(
        "core.dashboard_events.dashboard_event_bus.publish",
        lambda kind, data=None: events.append((kind, dict(data or {}))),
    )
    return bridge, events, ensured, hidden


# --------------------------------------------------------------------------- #
# summaries
# --------------------------------------------------------------------------- #
def test_strip_markdown_flattens_fences_links_urls_and_emphasis():
    raw = "## Result\n- Read **the config** at [docs](https://example.com/x)\n```py\nprint(1)\n```\nDone https://example.com/y."
    clean = presence_notify.strip_markdown(raw)
    assert "**" not in clean and "#" not in clean and "```" not in clean
    assert "https://" not in clean and "docs" in clean
    assert "Result" in clean and "the config" in clean


def test_summarize_speech_keeps_at_most_two_sentences():
    text = "First thing happened. Second thing happened. Third thing happened. Fourth thing happened."
    out = presence_notify.summarize_speech(text)
    assert out == "First thing happened. Second thing happened."


def test_summarize_speech_clips_a_long_first_sentence_with_an_ellipsis():
    long = "word " * 120 + "end."
    out = presence_notify.summarize_speech(long)
    assert len(out) <= presence_notify.MAX_SPEECH_CHARS
    assert out.endswith("...")
    assert "word" in out


def test_summarize_speech_handles_empty_and_whitespace():
    assert presence_notify.summarize_speech("") == ""
    assert presence_notify.summarize_speech("   \n  ") == ""
    assert presence_notify.summarize_speech(None) == ""


def test_summarize_speech_never_copies_a_long_raw_answer_verbatim():
    raw = "x" * 900
    out = presence_notify.summarize_speech(raw)
    assert len(out) <= presence_notify.MAX_SPEECH_CHARS
    assert len(out) < len(raw)


# --------------------------------------------------------------------------- #
# bridge say(title, speak)
# --------------------------------------------------------------------------- #
def test_bridge_say_stores_title_and_speak_and_clamps_the_title():
    bridge = PresenceBridge()
    snap = bridge.say("Heads up", title="T" * 200, speak=True, source="task")
    say = snap["say"]
    assert say["title"] == "T" * geometry.MAX_SAY_TITLE_CHARS
    assert say["speak"] is True
    assert say["source"] == "task"

    snap = bridge.say("quiet note")
    assert snap["say"]["title"] == ""
    assert snap["say"]["speak"] is False


def test_bridge_say_rejects_a_non_string_title():
    bridge = PresenceBridge()
    try:
        bridge.say("hello", title=7)
    except PresencePayloadError as exc:
        assert "title must be a string" in str(exc)
    else:  # pragma: no cover - the assertion above is the point
        raise AssertionError("a non-string title was accepted")


def test_the_say_route_passes_title_and_speak_and_rejects_a_bad_title():
    app = FastAPI()
    app.include_router(routes_presence_overlay.router)
    reset_presence_bridge()
    try:
        with TestClient(app) as client:
            r = client.post("/api/presence/say", json={"text": "Task finished.", "title": "Done", "speak": True})
            assert r.status_code == 200, r.text
            say = r.json().get("say") or client.get("/api/presence/snapshot").json().get("say")
            assert say["title"] == "Done"
            assert say["speak"] is True
            assert client.post("/api/presence/say", json={"text": "x", "title": 3}).status_code == 400
            r = client.post("/api/presence/say", json={"text": "plain"})
            assert r.status_code == 200
            say = r.json().get("say") or client.get("/api/presence/snapshot").json().get("say")
            assert say["title"] == ""
            assert say["speak"] is False
    finally:
        reset_presence_bridge()


# --------------------------------------------------------------------------- #
# notify_done / hide_overlay_if_idle
# --------------------------------------------------------------------------- #
def test_notify_done_speaks_a_summary_with_a_title_and_publishes_a_notice(monkeypatch):
    bridge, events, ensured, hidden = _wire(monkeypatch)
    raw = "**All done.** The report is at docs/report.md and the build passed.\n\n" + "Extra detail. " * 40
    snap = presence_notify.notify_done("Mission finished", raw)
    assert snap is not None
    assert len(ensured) == 1, "the overlay is launched when it is not already up"
    assert bridge.states and bridge.states[0]["state"] == "speaking"
    assert bridge.states[0]["rationale"] == "Mission finished"
    assert bridge.states[0]["reveal"] is True
    say = bridge.says[0]
    assert say["title"] == "Mission finished"
    assert say["speak"] is True
    assert say["source"] == "task"
    assert "**" not in say["text"]
    assert len(say["text"]) <= presence_notify.MAX_SPEECH_CHARS
    assert say["text"].count(". ") <= 1, "at most two sentences are read aloud"
    kinds = [k for k, _ in events]
    assert "rover_notice" in kinds
    payload = dict(events)["rover_notice"]
    assert payload["title"] == "Mission finished"
    assert payload["speak"] is True
    assert payload["text"] == say["text"]
    assert hidden and hidden[0] >= presence_notify.DONE_TTL_MS / 1000.0, "auto-hide is scheduled after the bubble"


def test_notify_done_keeps_the_overlay_up_and_skips_launch_while_monitoring(monkeypatch):
    bridge, events, ensured, hidden = _wire(monkeypatch, staying=True)
    presence_notify.notify_done("Heads up", "CPU is high.")
    assert ensured == [], "the monitor keeps the overlay up; no need to launch it"
    assert hidden == [], "never auto-hide while the monitor needs the overlay"
    assert bridge.says[0]["speak"] is True
    assert "rover_notice" in dict(events)


def test_notify_done_clamps_title_and_skips_empty_text(monkeypatch):
    bridge, *_ = _wire(monkeypatch)
    assert presence_notify.notify_done("T" * 200, "Done.") is not None
    assert len(bridge.says[0]["title"]) <= presence_notify.WAKE_TITLE_CHARS
    before = len(bridge.says)
    assert presence_notify.notify_done("", "") is None
    assert len(bridge.says) == before


def test_notify_done_can_stay_silent_and_use_a_separate_spoken_text(monkeypatch):
    bridge, events, ensured, hidden = _wire(monkeypatch)
    presence_notify.notify_done(
        "Watching", "Bubble text here.", speak=False, speak_text="Spoken words.", reveal=False, publish=False
    )
    say = bridge.says[0]
    assert say["speak"] is False
    assert say["text"] == "Spoken words."
    assert bridge.states == [], "reveal=False must not set a state"
    assert ensured == [] and events == [] and hidden == []


def test_hide_overlay_if_idle_respects_bubbles_turns_and_the_monitor(monkeypatch):
    bridge, *_ = _wire(monkeypatch)
    bridge.snap = {"say": {"text": "hi"}, "turn_active": False}
    presence_notify.hide_overlay_if_idle()
    assert bridge.hides == 0, "a bubble still on screen is not hidden"

    bridge.snap = {"say": None, "turn_active": True}
    presence_notify.hide_overlay_if_idle()
    assert bridge.hides == 0, "an open turn keeps the overlay"

    bridge.snap = {"say": None, "turn_active": False}
    presence_notify.hide_overlay_if_idle()
    assert bridge.hides == 1

    monkeypatch.setattr(presence_notify, "overlay_should_stay", lambda: True)
    bridge.snap = {"say": {"text": "x"}, "turn_active": False}
    presence_notify.hide_overlay_if_idle(force=True)
    assert bridge.hides == 1, "force never hides while the monitor is active"

    monkeypatch.setattr(presence_notify, "overlay_should_stay", lambda: False)
    bridge.snap = {"say": {"text": "x"}, "turn_active": False}
    presence_notify.hide_overlay_if_idle(force=True)
    assert bridge.hides == 2, "force clears a lingering bubble when monitoring stops"


# --------------------------------------------------------------------------- #
# notify_job_done
# --------------------------------------------------------------------------- #
def test_notify_job_done_titles_a_finished_mission_with_its_goal(monkeypatch):
    calls = []
    monkeypatch.setattr(presence_notify, "notify_done", lambda title, text, **kw: calls.append((title, text, kw)))
    job = SimpleNamespace(
        kind="mission.start",
        status="done",
        payload={"objective": "Compare three laptops under 60000"},
        result={"summary": "**Short list:** laptop A wins. It is cheapest. Third sentence."},
        error="",
    )
    presence_notify.notify_job_done(job)
    title, text, kw = calls[0]
    assert title.startswith("Mission finished: Compare three laptops")
    assert "Short list" in text, "notify_done receives the job's own text and strips markdown itself"
    assert kw["speak"] is True
    assert kw["source"] == "job"


def test_notify_job_done_marks_a_failed_job_as_failed(monkeypatch):
    calls = []
    monkeypatch.setattr(presence_notify, "notify_done", lambda title, text, **kw: calls.append((title, text)))
    job = SimpleNamespace(kind="research.deep", status="failed", payload={"question": "x"}, result=None, error="timed out")
    presence_notify.notify_job_done(job)
    assert calls[0][0].startswith("Research failed")
    assert "timed out" in calls[0][1]


def test_notify_job_done_skips_chat_kinds_cancelled_and_unfinished_jobs(monkeypatch):
    calls = []
    monkeypatch.setattr(presence_notify, "notify_done", lambda *a, **k: calls.append(a))
    for kind, status in (
        ("runtime.turn", "done"),
        ("agent.chat", "done"),
        ("voice.reply", "done"),
        ("channel.reply", "done"),
        ("pc.monitor", "done"),
        ("mission.start", "cancelled"),
        ("mission.start", "running"),
        ("mission.start", "queued"),
    ):
        job = SimpleNamespace(kind=kind, status=status, payload={"task": "t"}, result={"response": "r"}, error="")
        assert presence_notify.notify_job_done(job) is None, (kind, status)
    assert calls == []


def test_notify_job_done_never_raises_on_a_broken_job():
    assert presence_notify.notify_job_done(object()) is None


def test_notify_job_done_skips_monitor_intent_results(monkeypatch):
    calls = []
    monkeypatch.setattr(presence_notify, "notify_done", lambda *a, **k: calls.append(a))
    job = SimpleNamespace(
        kind="mission.start",
        status="done",
        payload={"task": "monitor my pc"},
        result={"response": "Monitoring your PC now.", "provider": "pc_monitor"},
        error="",
    )
    assert presence_notify.notify_job_done(job) is None
    assert calls == [], "a monitor start/stop answer is never announced again as a finished task"
