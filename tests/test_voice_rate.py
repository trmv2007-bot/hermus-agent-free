"""Speaking speed: one persisted preference, Piper honours it, the Room shows it."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest

from core.voice import prefs as voice_prefs_mod


@pytest.fixture
def data_home(tmp_path, monkeypatch):
    home = tmp_path / "data"
    monkeypatch.setenv("ROVER_DATA_DIR", str(home))
    monkeypatch.delenv("ROVER_VOICE_RATE", raising=False)
    return home


@pytest.fixture
def gateway(monkeypatch, data_home):
    """A gateway client with a capture engine, like tests/test_voice_live.py."""
    import core.speech as speech_mod

    class CaptureEngine:
        def __init__(self):
            self.calls: list[tuple] = []

        def synthesize(self, text, *a, **kw):
            self.calls.append((text, a, kw))
            return {"success": True, "audio_id": "a" * 32, "backend": "piper", "estimated_duration": 0.8}

        def status(self):
            return {"available": True, "backend": "piper", "setup": None}

    engine = CaptureEngine()
    monkeypatch.setattr(speech_mod, "speech_engine", engine)

    from fastapi.testclient import TestClient

    import gateway.gateway as gw

    with TestClient(gw.app) as client:
        client.engine = engine  # type: ignore[attr-defined]
        yield client


# --------------------------------------------------------------------------- #
# clamping and mapping
# --------------------------------------------------------------------------- #
def test_rate_is_clamped_to_the_range_every_backend_accepts():
    assert voice_prefs_mod.clamp_rate(165) == 165
    assert voice_prefs_mod.clamp_rate("200") == 200
    assert voice_prefs_mod.clamp_rate(200.6) == 201
    assert voice_prefs_mod.clamp_rate(5) == voice_prefs_mod.MIN_RATE == 80
    assert voice_prefs_mod.clamp_rate(9999) == voice_prefs_mod.MAX_RATE == 320


@pytest.mark.parametrize("bad", ["fast", "", None, True, False, [1], {"rate": 1}, float("nan"), float("inf")])
def test_a_rate_that_is_not_a_finite_number_is_refused(bad):
    with pytest.raises(voice_prefs_mod.VoicePrefsError):
        voice_prefs_mod.clamp_rate(bad)


def test_piper_length_scale_is_the_inverse_of_speed():
    assert voice_prefs_mod.length_scale_for(165) == 1.0
    assert voice_prefs_mod.length_scale_for(330) == voice_prefs_mod.length_scale_for(320) < 1.0
    assert voice_prefs_mod.length_scale_for(10) == voice_prefs_mod.length_scale_for(80) > 2.0
    slower = voice_prefs_mod.length_scale_for(132)
    faster = voice_prefs_mod.length_scale_for(206)
    assert slower > 1.0 > faster


# --------------------------------------------------------------------------- #
# persistence
# --------------------------------------------------------------------------- #
def test_prefs_default_round_trip_and_survive_a_fresh_read(data_home):
    assert voice_prefs_mod.voice_prefs() == {"rate": 165}
    saved = voice_prefs_mod.set_voice_prefs({"rate": 206, "bogus": "ignored"})
    assert saved == {"rate": 206}
    assert json.loads((data_home / voice_prefs_mod.PREFS_FILENAME).read_text(encoding="utf-8")) == {"rate": 206}
    assert voice_prefs_mod.voice_prefs() == {"rate": 206}


def test_env_sets_the_default_but_a_saved_pref_wins(data_home, monkeypatch):
    monkeypatch.setenv("ROVER_VOICE_RATE", "120")
    assert voice_prefs_mod.voice_prefs() == {"rate": 120}
    voice_prefs_mod.set_voice_prefs({"rate": 248})
    assert voice_prefs_mod.voice_prefs() == {"rate": 248}


def test_a_corrupt_prefs_file_falls_back_to_the_default(data_home):
    data_home.mkdir(parents=True, exist_ok=True)
    (data_home / voice_prefs_mod.PREFS_FILENAME).write_text("{not json", encoding="utf-8")
    assert voice_prefs_mod.voice_prefs() == {"rate": 165}


def test_empty_update_keeps_the_current_rate(data_home):
    voice_prefs_mod.set_voice_prefs({"rate": 206})
    assert voice_prefs_mod.set_voice_prefs({}) == {"rate": 206}
    with pytest.raises(voice_prefs_mod.VoicePrefsError):
        voice_prefs_mod.set_voice_prefs(["rate", 200])  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# Piper in-process uses length_scale
# --------------------------------------------------------------------------- #
def test_piper_in_process_passes_length_scale_for_the_requested_rate(tmp_path, monkeypatch):
    import core.speech as speech_mod

    seen = {}

    class FakeSynthesisConfig:
        def __init__(self, length_scale=None, **kw):
            self.length_scale = length_scale

    class FakeVoice:
        def synthesize(self, text, syn_config=None):
            seen["text"] = text
            seen["config"] = syn_config
            yield types.SimpleNamespace(audio_int16_bytes=b"\x00\x00" * 8, sample_rate=22050)

    fake_piper = types.ModuleType("piper")
    fake_piper.SynthesisConfig = FakeSynthesisConfig
    monkeypatch.setitem(sys.modules, "piper", fake_piper)

    engine = speech_mod.SpeechEngine(root=tmp_path / "speech")
    monkeypatch.setattr(engine, "_piper_voice", lambda model: FakeVoice())
    out = tmp_path / "clip.wav"

    engine._piper_in_process("hello there", Path("voice.onnx"), out, None, rate=206)
    assert isinstance(seen["config"], FakeSynthesisConfig)
    assert seen["config"].length_scale == voice_prefs_mod.length_scale_for(206)
    assert out.read_bytes()[:4] == b"RIFF"

    engine._piper_in_process("hello there", Path("voice.onnx"), out, None, rate=132)
    assert seen["config"].length_scale == voice_prefs_mod.length_scale_for(132)


def test_piper_in_process_still_works_on_a_piper_without_synthesis_config(tmp_path, monkeypatch):
    import core.speech as speech_mod

    class FakeVoice:
        def synthesize(self, text, syn_config=None):
            assert syn_config is None
            yield types.SimpleNamespace(audio_int16_bytes=b"\x00\x00" * 8, sample_rate=22050)

    fake_piper = types.ModuleType("piper")  # no SynthesisConfig attribute
    monkeypatch.setitem(sys.modules, "piper", fake_piper)
    engine = speech_mod.SpeechEngine(root=tmp_path / "speech")
    monkeypatch.setattr(engine, "_piper_voice", lambda model: FakeVoice())
    out = tmp_path / "clip.wav"
    engine._piper_in_process("hello", Path("voice.onnx"), out, None, rate=200)
    assert out.read_bytes()[:4] == b"RIFF"


# --------------------------------------------------------------------------- #
# the endpoints
# --------------------------------------------------------------------------- #
def test_prefs_endpoints_validate_and_persist(gateway, data_home):
    got = gateway.get("/voice/prefs")
    assert got.status_code == 200
    assert got.json() == {"ok": True, "prefs": {"rate": 165}}

    posted = gateway.post("/voice/prefs", json={"rate": 206})
    assert posted.status_code == 200
    assert posted.json() == {"ok": True, "prefs": {"rate": 206}}
    assert gateway.get("/voice/prefs").json()["prefs"] == {"rate": 206}

    clamped = gateway.post("/voice/prefs", json={"rate": 2000})
    assert clamped.status_code == 200
    assert clamped.json()["prefs"] == {"rate": 320}

    for bad in ("fast", None, True, [1], "nan", "inf"):
        refused = gateway.post("/voice/prefs", json={"rate": bad})
        assert refused.status_code == 400, bad
        assert refused.json()["ok"] is False
    assert gateway.get("/voice/prefs").json()["prefs"] == {"rate": 320}, "a bad payload leaves the old rate"


def test_status_reports_the_saved_rate(gateway):
    gateway.post("/voice/prefs", json={"rate": 132})
    assert gateway.get("/voice/live/status").json()["rate"] == 132
    assert gateway.get("/voice/status").json()["rate"] == 132


def test_spoken_replies_and_acks_use_the_saved_rate(gateway):
    gateway.post("/voice/prefs", json={"rate": 206})

    spoken = gateway.post("/voice/speak", json={"text": "One sentence here.", "session_id": "rate-1"})
    assert spoken.status_code == 200
    (_, args, _) = gateway.engine.calls[-1]
    assert args[1] == 206

    # An explicit per-request rate still wins and is clamped.
    explicit = gateway.post("/voice/speak", json={"text": "Another line.", "session_id": "rate-1", "rate": 9999})
    assert explicit.status_code == 200
    assert gateway.engine.calls[-1][1][1] == 320

    refused = gateway.post("/voice/speak", json={"text": "Third line.", "session_id": "rate-1", "rate": "fast"})
    assert refused.status_code == 400

    ack = gateway.post("/voice/ack", json={"text": "On it."})
    assert ack.status_code == 200
    _, ack_args, ack_kw = gateway.engine.calls[-1]
    assert ack_kw.get("rate", ack_args[1] if len(ack_args) > 1 else None) == 206


def test_room_reads_the_rate_and_builds_the_speed_control_without_markup():
    root = Path(__file__).resolve().parent.parent
    html = (root / "gateway/static/companion.html").read_text(encoding="utf-8")
    script = (root / "gateway/static/companion.js").read_text(encoding="utf-8")
    css = (root / "gateway/static/companion.css").read_text(encoding="utf-8")
    assert html.count("<input") == 1
    assert "speed-row" not in html and "speed-btn" not in html
    assert 'fetch("/voice/prefs"' in script
    assert "voice.rate = Number(body && body.rate)" in script
    assert "installSpeedRow" in script
    assert ".speed-row .speed-btn" in css
