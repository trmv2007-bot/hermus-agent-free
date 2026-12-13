"""Microphone commands — what the browser can open, and a self-test a person can run.

``hermus mic``             the recording devices, what the browser can open, and the fix for each one
``hermus mic devices``     the same, machine-readable with ``--json``
``hermus mic selftest``    record three seconds, play it back, transcribe it, speak, print four results

The self-test is one command on purpose: the person who cannot talk to Hermus is
the person least able to assemble a diagnostic, so the command has to do it for
them and say which of the four layers failed.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from ._common import CLIContext
from ._spec import Command


def _utf8_stdout() -> None:
    """Print real text on a cp1252 console instead of dying on a curly quote."""
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


def _configure_mic(subparsers) -> None:
    parser = subparsers.add_parser("mic", help="What microphone the browser can open, and a one-command self-test")
    sub = parser.add_subparsers(dest="mic_action")
    devices = sub.add_parser("devices", help="List recording devices, what a browser can open, and the fix for each")
    devices.add_argument("--json", dest="as_json", action="store_true", help="Machine-readable inventory")
    devices.add_argument("--fix", action="store_true", help="Open Windows Sound settings on the Recording tab")
    selftest = sub.add_parser(
        "selftest",
        help="Record three seconds, play it back, transcribe it, speak a reply, print four results",
    )
    selftest.add_argument("--json", dest="as_json", action="store_true", help="Machine-readable result")
    selftest.add_argument("--json-out", default=None, help="Also write the result to this file")
    selftest.add_argument("--port", type=int, default=0, help="Port for the one-page test server (default: any free one)")
    selftest.add_argument("--timeout", type=float, default=180.0, help="Seconds to wait for the browser")
    selftest.add_argument(
        "--no-browser",
        dest="no_browser",
        action="store_true",
        help="Print the URL and wait for a browser to open it (for automation)",
    )
    selftest.add_argument("--phrase", default=None, help="What the person should say (default: a fixed pangram)")
    selftest.add_argument("--stt-model", default=None, help="Transcription model (default: HERMUS_VOICE_STT_MODEL)")


def _page_path() -> Path:
    """The self-test page, which ships beside the room's other browser assets."""
    return Path(__file__).resolve().parents[1] / "gateway" / "static" / "mic-selftest.html"


def _print_inventory(inventory, stream=None) -> None:
    stream = stream or sys.stdout
    print("Hermus microphone", file=stream)
    print("", file=stream)
    print("  " + inventory.sentence(), file=stream)
    interesting = [d for d in inventory.devices if d.state != "not-present"]
    if interesting:
        print("", file=stream)
        print("  Recording devices:", file=stream)
        for device in interesting:
            state = "openable" if device.openable else device.state
            print(f"    {device.name:<46} {state}", file=stream)
        absent = len(inventory.devices) - len(interesting)
        if absent:
            print(f"    {'(' + str(absent) + ' more not connected)':<46}", file=stream)
    fixes = inventory.fixes()
    if fixes:
        print("", file=stream)
        print("  Fix:", file=stream)
        for fix in fixes:
            print(f"    {fix}", file=stream)
    if inventory.openable:
        print("", file=stream)
        print("  Then: hermus mic selftest", file=stream)


def _open_sound_settings() -> str:
    """Open Windows Sound settings on the Recording tab; return what happened."""
    if sys.platform != "win32":
        return "Sound settings can only be opened on Windows."
    try:
        subprocess.Popen(["rundll32.exe", "shell32.dll,Control_RunDLL", "mmsys.cpl,,1"], close_fds=True)
    except OSError as exc:
        return f"Sound settings could not be opened: {exc}"
    return "Opened Sound settings on the Recording tab: right-click the list, Show Disabled Devices, then enable one."


def _run_devices(args) -> int:
    from core.mic_devices import capture_inventory

    inventory = capture_inventory(refresh=True)
    if getattr(args, "as_json", False):
        print(json.dumps(inventory.as_dict(), indent=2, default=str))
    else:
        _print_inventory(inventory)
    if getattr(args, "fix", False):
        print("")
        print("  " + _open_sound_settings())
    return 0 if inventory.openable else 1


def _transcriber(model: str | None):
    from core.config import config
    from tools.voice import transcribe_audio

    # An empty model name is not "pick a default": faster-whisper rejects it and
    # the self-test would report a transcriber failure that is our own typo.
    selected = str(model or getattr(config, "voice_stt_model", "base") or "base")

    def transcribe(path: str) -> dict:
        return transcribe_audio(path, selected) or {}

    return transcribe


def _speaker():
    from core.speech import speech_engine

    def speak(text: str) -> dict:
        return speech_engine.synthesize(text) or {}

    return speak


def _run_selftest(args) -> int:
    from core import mic_selftest
    from core.mic_devices import capture_inventory

    page = _page_path()
    if not page.is_file():
        print(f"The self-test page is missing: {page}. This checkout is incomplete.", file=sys.stderr)
        return 2

    inventory = capture_inventory(refresh=True)
    phrase = str(getattr(args, "phrase", None) or mic_selftest.PHRASE)
    print("Hermus microphone self-test", flush=True)
    print("", flush=True)
    print("  " + inventory.sentence(), flush=True)
    fixes = inventory.fixes()
    if fixes:
        print("  Fix: " + fixes[0], flush=True)
        print("", flush=True)
    print(f'  Say this when the bar moves: "{phrase}"', flush=True)
    print("", flush=True)

    url_seen: list[str] = []

    def ready(url: str) -> None:
        url_seen.append(url)
        print(f"  Test page: {url}", flush=True)
        if getattr(args, "no_browser", False):
            print("  Waiting for a browser to open that URL…", flush=True)
        else:
            print("  Opening it in your browser — allow the microphone when it asks.", flush=True)

    # A model that cannot be downloaded yet is an answer the self-test reports
    # (check 3), not an exception that takes the run down.
    try:
        transcribe = _transcriber(getattr(args, "stt_model", None))
    except Exception as exc:  # noqa: BLE001
        transcribe = lambda _path, _exc=exc: {  # noqa: E731
            "success": False,
            "error": f"the transcriber is unavailable here: {type(_exc).__name__}: {_exc}",
        }
    try:
        speak = _speaker()
    except Exception as exc:  # noqa: BLE001
        speak = lambda _text, _exc=exc: {  # noqa: E731
            "success": False,
            "error": f"the voice backend is unavailable here: {type(_exc).__name__}: {_exc}",
        }

    outcome = mic_selftest.run(
        page_path=page,
        phrase=phrase,
        port=int(getattr(args, "port", 0) or 0),
        timeout=float(getattr(args, "timeout", 180.0) or 180.0),
        open_browser=not getattr(args, "no_browser", False),
        transcribe=transcribe,
        speak=speak,
        on_ready=ready,
    )

    if outcome.timed_out:
        url = outcome.url or (url_seen[0] if url_seen else "the test page")
        print("", flush=True)
        print(f"  The browser never finished. Open {url} and run the test there, or pass --no-browser", file=sys.stdout)
        print("  and drive that URL yourself. Nothing was recorded.", flush=True)
        return 2

    result = outcome.result
    assert result is not None
    print(result.render(), flush=True)
    if not result.device_opened:
        print("", flush=True)
        print("  What to do on this machine:", flush=True)
        for fix in (fixes or ("Connect a microphone, then run this command again.",))[:3]:
            print(f"    {fix}", flush=True)
        from core.mic_devices import permission_fix

        print(f"    {permission_fix(outcome.url)}", flush=True)
    elif result.checks[1].ok and not result.checks[2].ok:
        print("", flush=True)
        print("  The microphone works and audio arrived; the transcription layer is what failed.", flush=True)
    elif not result.checks[3].ok:
        print("", flush=True)
        print("  The microphone and transcriber work; the reply voice is what failed.", flush=True)
    print("", flush=True)

    payload = {"result": result.as_dict(), "inventory": outcome.inventory.as_dict(), "url": outcome.url}
    if getattr(args, "json_out", None):
        try:
            Path(args.json_out).write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
        except OSError as exc:
            print(f"  (could not write {args.json_out}: {exc})", file=sys.stderr)
    if getattr(args, "as_json", False):
        print(json.dumps(payload, indent=2, default=str))
    return 0 if result.ok else 1


def _run_mic(args, ctx: CLIContext) -> int:
    _utf8_stdout()
    action = getattr(args, "mic_action", None)
    if action == "selftest":
        return _run_selftest(args)
    return _run_devices(args)


COMMANDS = (
    Command(
        name="mic",
        help="What microphone the browser can open, and a one-command self-test",
        configure=_configure_mic,
        run=_run_mic,
    ),
)
