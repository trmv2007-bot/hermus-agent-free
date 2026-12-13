"""One command that answers four questions about this machine's microphone path.

A person who cannot talk to Hermus has no way to tell which layer failed: the
recording device, the browser's permission, the transcriber, or the voice. This
module records three seconds through the product's real browser path, measures
the audio, transcribes it, speaks a reply, and judges the four questions
separately:

1. did the device open?
2. did audio arrive (peak and RMS, so silence is distinguishable from a failure)?
3. did the transcription match what was said?
4. did the reply speak?

The judgement is pure and lives here so a test can state each branch; the
browser page only measures and posts numbers. Nothing in this module knows the
CLI's flags or the product's HTTP routes, which is why a stranger's machine and
CI can both run it without the room.
"""

from __future__ import annotations

import json
import math
import re
import threading
import time
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from core.mic_devices import MicInventory, capture_inventory, failure_line

#: What the person is asked to say. Short enough for three seconds, and made of
#: ordinary English words a transcriber is unlikely to invent.
PHRASE = "the quick brown fox jumps over the lazy dog"

#: A recording below this peak is silence, not a working device. -60 dBFS is the
#: floor of a 16-bit capture that heard nothing at all.
SILENCE_DBFS = -60.0

#: A transcript this far off what was said is a transcription failure, not an
#: accent. Nine words allow three substitutions at 33 %.
MATCH_MAX_WER = 0.40

TAG_RE = re.compile(r"[^a-z0-9' ]+")


@dataclass(frozen=True)
class Check:
    """One of the four answers, with the measurement behind it."""

    key: str
    label: str
    ok: bool
    detail: str

    def as_dict(self) -> dict:
        return {"key": self.key, "label": self.label, "ok": self.ok, "detail": self.detail}


@dataclass(frozen=True)
class SelfTestResult:
    checks: tuple[Check, ...]
    phrase: str
    transcript: str = ""
    matched_words: int = 0
    total_words: int = 0
    wer: float = 1.0
    peak_dbfs: float | None = None
    rms_dbfs: float | None = None
    device_opened: bool = False

    @property
    def ok(self) -> bool:
        return all(check.ok for check in self.checks)

    @property
    def passed(self) -> int:
        return sum(1 for check in self.checks if check.ok)

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "passed": self.passed,
            "total": len(self.checks),
            "phrase": self.phrase,
            "transcript": self.transcript,
            "matched_words": self.matched_words,
            "total_words": self.total_words,
            "wer": round(self.wer, 4),
            "peak_dbfs": self.peak_dbfs,
            "rms_dbfs": self.rms_dbfs,
            "device_opened": self.device_opened,
            "checks": [check.as_dict() for check in self.checks],
        }

    def reason(self) -> str:
        """The first failing check, as one line — what a person reads first."""
        for check in self.checks:
            if not check.ok:
                detail = check.detail if len(check.detail) <= 180 else check.detail[:177].rstrip() + "..."
                return f"{check.label}: {detail}"
        return "all four answers are yes"

    def render(self) -> str:
        """The printed block: four lines, then the one-line verdict."""
        width = max(len(check.label) for check in self.checks)
        lines = []
        for index, check in enumerate(self.checks, start=1):
            mark = "yes" if check.ok else "NO "
            lines.append(f"  {index}. {check.label.ljust(width)}  {mark}  {check.detail}")
        verdict = f"{self.passed} of {len(self.checks)} passed" if self.ok else f"FAILED — {self.reason()}"
        lines.append("")
        lines.append(f"  result: {verdict}")
        return "\n".join(lines)


def normalise(text: str) -> list[str]:
    """Lowercase words with punctuation removed, for a word-level comparison."""
    cleaned = TAG_RE.sub(" ", str(text or "").lower().replace("-", " "))
    return [word for word in cleaned.split() if word]


def word_error_rate(expected: str, heard: str) -> tuple[int, int, float]:
    """(matched, total, WER) over a word-level edit distance."""
    want = normalise(expected)
    got = normalise(heard)
    if not want:
        return 0, 0, 1.0
    # Classic Levenshtein over words; matched = total - distance.
    previous = list(range(len(got) + 1))
    for i, wanted in enumerate(want, start=1):
        current = [i]
        for j, heard_word in enumerate(got, start=1):
            cost = 0 if wanted == heard_word else 1
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + cost))
        previous = current
    distance = previous[-1]
    return max(0, len(want) - distance), len(want), min(1.0, distance / len(want))


def _fmt_db(value: float | None) -> str:
    if value is None:
        return "unmeasured"
    if value <= SILENCE_DBFS:
        return "-inf dBFS (silence)"
    return f"{value:.1f} dBFS"


def _number(value, default: float | None = None) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(number):
        return default
    return number


def judge(payload: dict, phrase: str = PHRASE, inventory: MicInventory | None = None) -> SelfTestResult:
    """Turn the page's measurements into the four answers.

    Every branch states what was measured; none of them can turn a failure into
    a pass by leaving a field empty. ``inventory`` is the one the run already
    read, so the sentence a failed device gets describes the machine the run is
    on rather than whatever a second read happens to answer.
    """
    payload = payload or {}
    phrase = str(payload.get("phrase") or phrase)
    device = payload.get("device") or {}
    audio = payload.get("audio") or {}
    transcribed = payload.get("transcript") or {}
    reply = payload.get("reply") or {}

    opened = bool(device.get("opened"))
    error_name = str(device.get("error") or "")
    error_message = str(device.get("message") or "")
    label = str(device.get("label") or "the microphone")

    if opened:
        rate = _number(device.get("sample_rate"), 0) or 0
        seconds = _number(device.get("seconds"), 0) or 0
        device_detail = f"{label}, {int(rate)} Hz, {seconds:.2f} s captured"
    else:
        device_detail = failure_line(error_name, error_message, inventory=inventory)

    peak = _number(audio.get("peak_dbfs"))
    rms = _number(audio.get("rms_dbfs"))
    silent = peak is None or peak <= SILENCE_DBFS

    if not opened:
        audio_detail = "not measured — the device did not open, so no audio could arrive"
    elif silent:
        # A device that opened and delivered digital silence has a peak of zero,
        # which is -inf dBFS — not "unmeasured", which would read as a missing check.
        peak_text = "-inf dBFS (silence)" if peak is None else _fmt_db(peak)
        rms_text = "-inf dBFS (silence)" if rms is None else _fmt_db(rms)
        audio_detail = f"silent — peak {peak_text}, RMS {rms_text} (the device opened but no sound arrived)"
    else:
        audio_detail = f"peak {_fmt_db(peak)}, RMS {_fmt_db(rms)}"

    transcript = str(transcribed.get("text") or "").strip()
    transcribe_error = str(transcribed.get("error") or "")
    matched = total = 0
    wer = 1.0
    if not opened or silent:
        transcription_detail = "not run — there was no audio to transcribe"
    elif transcribe_error:
        transcription_detail = f"the transcriber failed: {transcribe_error}"
    else:
        matched, total, wer = word_error_rate(phrase, transcript)
        heard = transcript or "(nothing)"
        transcription_detail = f'heard "{heard}" — {matched}/{total} words, WER {wer * 100:.1f} %'

    spoke = bool(reply.get("spoke"))
    reply_error = str(reply.get("error") or "")
    reply_backend = str(reply.get("backend") or "unknown")
    reply_peak = _number(reply.get("peak_dbfs"))
    if spoke:
        measured = f", measured {_fmt_db(reply_peak)}" if reply_peak is not None else ", level not measurable here"
        reply_detail = f"{reply_backend}{measured}"
    elif reply_error:
        reply_detail = f"no — {reply_error}"
    else:
        reply_detail = "no — the reply produced no audio"

    checks = (
        Check("device", "device opened", opened, device_detail),
        Check("audio", "audio arrived", opened and not silent, audio_detail),
        Check("transcription", "transcription matched", bool(transcript) and wer <= MATCH_MAX_WER, transcription_detail),
        Check("reply", "reply spoke", spoke, reply_detail),
    )
    return SelfTestResult(
        checks=checks,
        phrase=phrase,
        transcript=transcript,
        matched_words=matched,
        total_words=total,
        wer=wer,
        peak_dbfs=peak,
        rms_dbfs=rms,
        device_opened=opened,
    )


@dataclass
class Session:
    """What one self-test run holds while the browser is open."""

    page_path: Path
    phrase: str
    inventory: MicInventory
    transcribe: Callable[[str], dict]
    speak: Callable[[str], dict]
    audio_dir: Path
    payload: dict | None = None
    error: str = ""
    _done: threading.Event = field(default_factory=threading.Event)

    def finish(self, payload: dict) -> None:
        self.payload = payload
        self._done.set()

    def wait(self, timeout: float) -> dict | None:
        self._done.wait(max(0.1, timeout))
        return self.payload

    @property
    def timed_out(self) -> bool:
        return self.payload is None


class _Handler(BaseHTTPRequestHandler):
    server_version = "HermusMicSelfTest/1.0"

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003 - stdlib signature
        # Nothing this page does is worth a console line; the run prints its own.
        return

    # ------------------------------------------------------------------ helpers
    @property
    def session(self) -> Session:
        return self.server.session  # type: ignore[attr-defined]

    def _json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def _file(self, path: Path, content_type: str) -> None:
        if not path.is_file():
            self._json({"ok": False, "error": "not found"}, status=404)
            return
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    # ------------------------------------------------------------------ routes
    def do_GET(self) -> None:  # noqa: N802 - stdlib signature
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._file(self.session.page_path, "text/html; charset=utf-8")
            return
        if path == "/inventory":
            self._json({"ok": True, "phrase": self.session.phrase, "inventory": self.session.inventory.as_dict()})
            return
        if path == "/health":
            self._json({"ok": True, "done": self.session.payload is not None})
            return
        if path.startswith("/speech/"):
            name = path.rsplit("/", 1)[-1]
            if name != Path(name).name:
                self._json({"ok": False, "error": "bad name"}, status=400)
                return
            self._file(self.session.audio_dir / name, "audio/wav")
            return
        self._json({"ok": False, "error": "not found"}, status=404)

    def do_POST(self) -> None:  # noqa: N802 - stdlib signature
        path = self.path.split("?", 1)[0]
        try:
            if path == "/transcribe":
                self._transcribe()
            elif path == "/speak":
                self._speak()
            elif path == "/result":
                self._result()
            else:
                self._json({"ok": False, "error": "not found"}, status=404)
        except Exception as exc:  # noqa: BLE001 - the page must always get an answer
            self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, status=500)

    def _transcribe(self) -> None:
        body = self._body()
        if not body:
            self._json({"ok": False, "error": "empty audio body"}, status=400)
            return
        target = self.session.audio_dir / "input.wav"
        target.write_bytes(body)
        started = time.monotonic()
        try:
            result = self.session.transcribe(str(target)) or {}
        except Exception as exc:  # noqa: BLE001 - a missing model is an answer, not a crash
            self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}", "seconds": round(time.monotonic() - started, 2)})
            return
        self._json(
            {
                "ok": bool(result.get("success")),
                "text": str(result.get("text") or ""),
                "backend": str(result.get("backend") or ""),
                "error": "" if result.get("success") else str(result.get("error") or "transcription failed"),
                "setup": result.get("setup") or result.get("hint") or "",
                "seconds": round(time.monotonic() - started, 2),
            }
        )

    def _speak(self) -> None:
        try:
            payload = json.loads(self._body() or b"{}")
        except json.JSONDecodeError:
            payload = {}
        text = str(payload.get("text") or "").strip()
        if not text:
            self._json({"ok": False, "error": "text required"}, status=400)
            return
        try:
            result = self.session.speak(text) or {}
        except Exception as exc:  # noqa: BLE001
            self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
            return
        if not result.get("success"):
            self._json(
                {"ok": False, "error": str(result.get("error") or "no local speech backend"), "setup": result.get("setup") or ""}
            )
            return
        source = Path(str(result.get("path") or ""))
        if source.is_file():
            name = "reply" + (source.suffix or ".wav")
            (self.session.audio_dir / name).write_bytes(source.read_bytes())
            self._json({"ok": True, "audio_url": f"/speech/{name}", "backend": str(result.get("backend") or "")})
            return
        self._json({"ok": False, "error": "the speech backend produced no audio file"})

    def _result(self) -> None:
        try:
            payload = json.loads(self._body() or b"{}")
        except json.JSONDecodeError:
            self._json({"ok": False, "error": "result must be JSON"}, status=400)
            return
        judged = judge(payload, phrase=self.session.phrase, inventory=self.session.inventory)
        self.session.finish(payload)
        # The verdict comes back with the POST, so the page can show the four
        # lines even though the process that served it exits a moment later.
        self._json({"ok": True, "all_ok": judged.ok, "passed": judged.passed, "checks": [c.as_dict() for c in judged.checks]})


class SelfTestServer(ThreadingHTTPServer):
    """A one-page HTTP server on loopback; the page is the only client."""

    daemon_threads = True

    def __init__(self, session: Session, host: str = "127.0.0.1", port: int = 0) -> None:
        self.session = session
        super().__init__((host, port), _Handler)

    @property
    def port(self) -> int:
        return int(self.server_address[1])

    @property
    def url(self) -> str:
        host = "127.0.0.1" if self.server_address[0] in ("0.0.0.0", "::") else str(self.server_address[0])
        return f"http://{host}:{self.port}/"


@dataclass
class Outcome:
    """Everything one run produced, so the CLI (or a test) can print or assert it."""

    result: SelfTestResult | None
    inventory: MicInventory
    url: str = ""
    timed_out: bool = False
    transcript_backend: str = ""
    speak_backend: str = ""


def run(
    *,
    page_path: Path | str,
    phrase: str = PHRASE,
    host: str = "127.0.0.1",
    port: int = 0,
    timeout: float = 180.0,
    open_browser: bool = True,
    transcribe: Callable[[str], dict] | None = None,
    speak: Callable[[str], dict] | None = None,
    audio_dir: Path | str | None = None,
    on_ready: Callable[[str], None] | None = None,
) -> Outcome:
    """Serve the page, open it, and come back with the browser's four answers."""
    import tempfile

    inventory = capture_inventory(refresh=True)
    transient = None
    if audio_dir is None:
        transient = tempfile.TemporaryDirectory(prefix="hermus-mic-selftest-")
        audio_root = Path(transient.name)
    else:
        audio_root = Path(audio_dir)
        audio_root.mkdir(parents=True, exist_ok=True)

    session = Session(
        page_path=Path(page_path),
        phrase=phrase,
        inventory=inventory,
        transcribe=transcribe or _no_transcriber,
        speak=speak or _no_speaker,
        audio_dir=audio_root,
    )
    server = SelfTestServer(session, host=host, port=port)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True, name="hermus-mic-selftest")
    thread.start()
    outcome = Outcome(result=None, inventory=inventory, url=server.url)
    try:
        if on_ready is not None:
            on_ready(server.url)
        if open_browser:
            try:
                webbrowser.open(server.url)
            except Exception:  # noqa: BLE001 - a headless box still has the URL
                pass
        payload = session.wait(timeout)
        if payload is None:
            outcome.timed_out = True
            return outcome
        outcome.result = judge(payload, phrase=phrase, inventory=inventory)
        outcome.transcript_backend = str((payload.get("transcript") or {}).get("backend") or "")
        outcome.speak_backend = str((payload.get("reply") or {}).get("backend") or "")
        return outcome
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        if transient is not None:
            transient.cleanup()


def _no_transcriber(path: str) -> dict:
    return {"success": False, "error": "no transcriber was configured for this run"}


def _no_speaker(text: str) -> dict:
    return {"success": False, "error": "no speech backend was configured for this run"}


__all__ = [
    "MATCH_MAX_WER",
    "PHRASE",
    "SILENCE_DBFS",
    "Check",
    "Outcome",
    "SelfTestResult",
    "SelfTestServer",
    "Session",
    "judge",
    "normalise",
    "run",
    "word_error_rate",
]
