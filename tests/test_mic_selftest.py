"""The self-test judgement and the one-page server that carries it.

The browser page only measures; the four answers are decided here, so every
branch — device failed, device opened but heard silence, transcript wrong,
reply silent — can be stated in a test instead of being hoped for on hardware.
"""

from __future__ import annotations

import json
import socket
import threading
import urllib.request
from pathlib import Path

import pytest

from core import mic_selftest
from core.mic_devices import ACTIVE, DISABLED, CaptureDevice, MicInventory
from core.mic_selftest import (
    MATCH_MAX_WER,
    PHRASE,
    SelfTestServer,
    Session,
    judge,
    normalise,
    run,
    word_error_rate,
)

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "gateway" / "static" / "mic-selftest.html"

#: A machine whose only recording device is a disabled Stereo Mix. Held here so
#: the failure sentence is asserted against a known inventory instead of whatever
#: the machine running the suite happens to have (CI has no audio hardware).
NO_DEVICE = MicInventory(
    supported=True,
    devices=(CaptureDevice("Stereo Mix (Realtek(R) Audio)", DISABLED, "loopback", "loop"),),
)


def payload(**overrides) -> dict:
    """A complete run: the device opened, speech arrived, and the reply spoke."""
    body = {
        "phrase": PHRASE,
        "device": {"opened": True, "label": "Microphone (Realtek(R) Audio)", "sample_rate": 48000, "seconds": 3.0},
        "audio": {"peak_dbfs": -6.0, "rms_dbfs": -20.5},
        "transcript": {"text": PHRASE, "backend": "faster-whisper"},
        "reply": {"spoke": True, "backend": "piper", "peak_dbfs": -12.0},
    }
    body.update(overrides)
    return body


# ------------------------------------------------------------------- the words
def test_normalise_strips_punctuation_and_case():
    assert normalise("The quick, brown FOX!") == ["the", "quick", "brown", "fox"]


def test_an_exact_transcript_is_a_perfect_match():
    matched, total, wer = word_error_rate(PHRASE, PHRASE)
    assert (matched, total, wer) == (9, 9, 0.0)


def test_punctuation_and_case_do_not_lose_a_word():
    matched, _total, wer = word_error_rate(PHRASE, "The quick brown fox jumps over the lazy dog.")
    assert matched == 9 and wer == 0.0


def test_one_wrong_word_is_still_a_match():
    matched, _total, wer = word_error_rate(PHRASE, "the quick brown fox jumps over the lazy cat")
    assert matched == 8 and wer == pytest.approx(1 / 9) and wer <= MATCH_MAX_WER


def test_nonsense_is_not_a_match():
    _matched, _total, wer = word_error_rate(PHRASE, "hello there")
    assert wer > MATCH_MAX_WER


def test_a_missing_word_costs_one_edit():
    _matched, _total, wer = word_error_rate(PHRASE, "the quick brown fox jumps over the dog")
    assert wer == pytest.approx(1 / 9)


# ------------------------------------------------------------------ the answers
def test_all_four_answers_are_yes_on_a_working_path():
    result = judge(payload())
    assert result.ok and result.passed == 4
    assert [check.key for check in result.checks] == ["device", "audio", "transcription", "reply"]
    assert result.peak_dbfs == pytest.approx(-6.0)
    assert result.rms_dbfs == pytest.approx(-20.5)
    assert "4 of 4 passed" in result.render()


def test_a_device_that_cannot_open_is_named_and_the_rest_is_not_run():
    result = judge(
        payload(device={"opened": False, "error": "NotFoundError", "message": "Requested device not found"}),
        inventory=NO_DEVICE,
    )
    assert not result.ok
    device, audio, transcription, reply = result.checks
    assert device.ok is False
    assert "No microphone the browser can open" in device.detail
    assert "the device did not open" in audio.detail
    assert "no audio to transcribe" in transcription.detail
    assert reply.ok is True, "the reply voice is a separate layer and still gets tested"
    assert "device opened" in result.reason()


def test_a_device_that_opens_but_hears_nothing_is_not_a_device_failure():
    result = judge(payload(audio={"peak_dbfs": None, "rms_dbfs": None}))
    device, audio, _transcription, _reply = result.checks
    assert device.ok is True
    assert audio.ok is False
    assert "silent" in audio.detail
    assert "no sound arrived" in audio.detail
    assert "-inf dBFS" in audio.detail


def test_a_quiet_but_real_signal_is_not_called_silence():
    result = judge(payload(audio={"peak_dbfs": -35.0, "rms_dbfs": -50.0}))
    assert result.checks[1].ok is True
    assert "peak -35.0 dBFS" in result.checks[1].detail


def test_a_at_the_silence_floor_is_silence():
    result = judge(payload(audio={"peak_dbfs": mic_selftest.SILENCE_DBFS, "rms_dbfs": -80.0}))
    assert result.checks[1].ok is False


def test_a_wrong_transcript_says_what_was_heard_and_how_far_off_it_was():
    result = judge(payload(transcript={"text": "hello there", "backend": "faster-whisper"}))
    check = result.checks[2]
    assert check.ok is False
    assert 'heard "hello there"' in check.detail
    assert "WER" in check.detail
    assert not result.ok


def test_a_transcriber_error_is_reported_as_the_transcriber():
    result = judge(payload(transcript={"error": "faster-whisper is not installed"}))
    assert result.checks[2].ok is False
    assert "faster-whisper is not installed" in result.checks[2].detail


def test_a_silent_reply_is_its_own_failure():
    result = judge(payload(reply={"spoke": False, "error": "no local speech backend"}))
    assert result.checks[3].ok is False
    assert "no local speech backend" in result.checks[3].detail
    assert "reply spoke" in result.reason()


def test_a_reply_through_the_browser_voice_cannot_claim_a_measurement():
    result = judge(payload(reply={"spoke": True, "backend": "browser speech synthesis", "peak_dbfs": None}))
    assert result.checks[3].ok is True
    assert "browser speech synthesis" in result.checks[3].detail
    assert "measured" not in result.checks[3].detail


def test_the_printed_block_has_four_numbered_answers_and_one_verdict():
    text = judge(payload()).render()
    lines = [line for line in text.splitlines() if line.strip()]
    assert lines[0].startswith("  1. device opened")
    assert lines[3].startswith("  4. reply spoke")
    assert lines[-1].strip() == "result: 4 of 4 passed"


def test_the_json_shape_carries_every_measurement():
    body = judge(payload()).as_dict()
    assert body["ok"] is True
    assert body["wer"] == 0.0
    assert body["total_words"] == 9
    assert [check["key"] for check in body["checks"]] == ["device", "audio", "transcription", "reply"]


# --------------------------------------------------------------- the http server
@pytest.fixture()
def session(tmp_path):
    return Session(
        page_path=PAGE,
        phrase=PHRASE,
        inventory=MicInventory(supported=True, devices=(CaptureDevice("Microphone (Realtek)", ACTIVE),)),
        transcribe=lambda path: {"success": True, "text": PHRASE, "backend": "stub"},
        speak=lambda text: {"success": True, "backend": "stub"},
        audio_dir=tmp_path,
    )


@pytest.fixture()
def server(session):
    host = SelfTestServer(session)
    thread = threading.Thread(target=host.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    yield host
    host.shutdown()
    host.server_close()
    thread.join(timeout=2)


def get(url: str) -> tuple[int, bytes]:
    with urllib.request.urlopen(url, timeout=5) as response:  # noqa: S310 - loopback only
        return response.status, response.read()


def post(url: str, body: bytes, content_type: str = "application/json") -> dict:
    request = urllib.request.Request(url, data=body, headers={"Content-Type": content_type}, method="POST")
    with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310 - loopback only
        return json.loads(response.read())


def test_the_page_is_served_from_the_asset_file(server):
    status, body = get(server.url)
    assert status == 200
    assert b"Microphone self-test" in body
    assert b"getUserMedia" in body
    assert b"__selftest" in body


def test_the_page_is_told_what_to_say_and_what_this_machine_has(server):
    _status, body = get(server.url + "inventory")
    payload = json.loads(body)
    assert payload["ok"] is True
    assert payload["phrase"] == PHRASE
    assert payload["inventory"]["sentence"].startswith("1 microphone the browser can open")


def test_the_browser_can_ask_for_a_transcription(server):
    response = post(server.url + "transcribe", b"RIFF-not-really-a-wav", "audio/wav")
    assert response["ok"] is True
    assert response["text"] == PHRASE


def test_a_transcriber_that_raises_is_an_answer_not_a_crash(session):
    def boom(path):
        raise RuntimeError("no model on disk")

    session.transcribe = boom
    host = SelfTestServer(session)
    thread = threading.Thread(target=host.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        response = post(host.url + "transcribe", b"RIFF", "audio/wav")
        assert response["ok"] is False
        assert "no model on disk" in response["error"]
    finally:
        host.shutdown()
        host.server_close()
        thread.join(timeout=2)


def test_posting_the_measurements_returns_the_four_checks(server, session):
    response = post(server.url + "result", json.dumps(payload()).encode("utf-8"))
    assert response["all_ok"] is True
    assert len(response["checks"]) == 4
    assert session.wait(0.1) is not None


def test_the_server_judges_once_and_keeps_the_payload(server, session):
    post(server.url + "result", json.dumps(payload(device={"opened": False, "error": "NotFoundError"})).encode())
    result = judge(session.wait(0.5))
    assert result.device_opened is False
    assert result.checks[0].ok is False


# --------------------------------------------------------------------- the run
def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def test_a_run_that_nobody_opens_times_out_and_closes_its_port():
    port = _free_port()
    outcome = run(page_path=PAGE, port=port, timeout=0.4, open_browser=False)
    assert outcome.timed_out is True
    assert outcome.result is None
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", port))  # the port is free again: the server was closed


def test_a_run_returns_the_verdict_once_a_browser_posts_it():
    port = _free_port()
    seen: list[str] = []

    def drive(url: str) -> None:
        seen.append(url)
        page = url + "inventory"
        get(page)
        post(url + "result", json.dumps(payload()).encode("utf-8"))

    outcome = run(page_path=PAGE, port=port, timeout=15.0, open_browser=False, on_ready=drive)
    assert outcome.timed_out is False
    assert outcome.result is not None and outcome.result.ok
    assert seen and seen[0].startswith("http://127.0.0.1:")
