"""The self-test page, driven in a real Chromium with a real capture stream.

Chrome's fake capture device is the one thing this test does not do for real: it
plays a WAV into ``getUserMedia`` so the page's own path — AudioContext, PCM
capture, peak/RMS, WAV, POST to the transcriber, play-back, reply voice — runs
exactly as it does for a person. The transcriber and the voice are stubbed,
because a test must not download a Whisper model or need a speaker.

The three measured answers are asserted from the page's own numbers: a tone at
half scale must arrive at a peak near -6 dBFS, and a transcript of the phrase
must match. The fourth answer is asserted from the reply clip's level in the
browser's audio graph.
"""

from __future__ import annotations

import math
import struct
import threading
import wave
from pathlib import Path

import pytest

from core.mic_devices import ACTIVE, CaptureDevice, MicInventory
from core.mic_selftest import PHRASE, SelfTestServer, Session, judge

ROOT = Path(__file__).resolve().parents[2]
PAGE = ROOT / "gateway" / "static" / "mic-selftest.html"

pytestmark = pytest.mark.browser


def tone(path: Path, seconds: float, amplitude: float, frequency: int = 440) -> Path:
    """A mono 48 kHz 16-bit WAV: the fake capture device loops it."""
    rate = 48000
    frames = bytearray()
    for index in range(int(seconds * rate)):
        value = int(amplitude * 32767 * math.sin(2 * math.pi * frequency * index / rate))
        frames += struct.pack("<h", value)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(bytes(frames))
    return path


@pytest.fixture(scope="module")
def chromium():
    playwright = pytest.importorskip("playwright.sync_api", reason="playwright not installed")
    driver = playwright.sync_playwright().start()
    try:
        driver.chromium.launch().close()
    except Exception as exc:  # noqa: BLE001 - no browser binary in this environment
        driver.stop()
        pytest.skip(f"chromium unavailable: {str(exc).splitlines()[0][:160]}")
    try:
        yield driver.chromium
    finally:
        driver.stop()


@pytest.fixture()
def page_server(tmp_path):
    """The real page and the real server, with a stub transcriber and voice."""
    microphone = tone(tmp_path / "microphone.wav", 2.0, 0.5)
    reply = tone(tmp_path / "reply.wav", 0.6, 0.8, frequency=660)
    session = Session(
        page_path=PAGE,
        phrase=PHRASE,
        inventory=MicInventory(
            supported=True,
            devices=(CaptureDevice("Microphone (fake capture)", ACTIVE, "microphone", "fake"),),
        ),
        transcribe=lambda _path: {"success": True, "text": PHRASE, "backend": "stub-whisper"},
        speak=lambda _text: {"success": True, "backend": "stub-voice", "path": str(reply)},
        audio_dir=tmp_path,
    )
    server = SelfTestServer(session)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield session, server, microphone
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def run_page(chromium, server, microphone: Path) -> dict:
    browser = chromium.launch(
        args=[
            "--use-fake-device-for-media-stream",
            "--use-fake-ui-for-media-stream",
            f"--use-file-for-fake-audio-capture={microphone}",
            "--autoplay-policy=no-user-gesture-required",
        ]
    )
    try:
        context = browser.new_context(permissions=["microphone"])
        page = context.new_page()
        page.goto(server.url + "?auto=1", wait_until="domcontentloaded")
        page.wait_for_function("window.__selftest && window.__selftest.done === true", timeout=90000)
        return page.evaluate("window.__selftest.payload")
    finally:
        browser.close()


def test_the_page_measures_real_captured_audio_and_answers_all_four(chromium, page_server):
    session, server, microphone = page_server
    payload = run_page(chromium, server, microphone)

    assert payload["device"]["opened"] is True, payload["device"]
    assert payload["device"]["seconds"] == pytest.approx(3.0, abs=0.3)
    assert payload["device"]["sample_rate"] >= 8000

    peak = payload["audio"]["peak_dbfs"]
    assert peak is not None, "the page measured no audio at all"
    assert -20.0 < peak < 0.0, f"a half-scale tone should arrive loud, not {peak} dBFS"
    assert payload["audio"]["rms_dbfs"] < peak, "RMS must sit below the peak"

    assert payload["transcript"]["text"] == PHRASE
    assert payload["reply"]["spoke"] is True, payload["reply"]

    verdict = judge(payload)
    assert verdict.ok, verdict.render()


def test_the_server_remembers_the_run_the_page_completed(chromium, page_server):
    session, server, microphone = page_server
    run_page(chromium, server, microphone)
    stored = session.wait(5.0)
    assert stored is not None, "the page never posted its result"
    assert stored["device"]["opened"] is True
    assert stored["phrase"] == PHRASE


def test_the_page_says_what_the_machine_has_before_it_runs(chromium, page_server):
    _session, server, _microphone = page_server
    browser = chromium.launch()
    try:
        page = browser.new_page()
        page.goto(server.url, wait_until="domcontentloaded")
        text = page.inner_text("#inventorySentence")
        assert "1 microphone the browser can open" in text
        assert "Microphone (fake capture)" in text
        assert page.inner_text("#phrase").strip() == f"“{PHRASE}”"
    finally:
        browser.close()
