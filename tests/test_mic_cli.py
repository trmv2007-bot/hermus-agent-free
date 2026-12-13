"""``hermus mic``: what a person sees on a machine with no microphone at all.

The last test is the one the brief is about: on a PC where no browser can open a
recording device, the command must name the reason, the fix, and all four results
— and exit nonzero — instead of printing nothing or a stack trace.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from core import mic_devices, mic_selftest
from core.mic_devices import DISABLED, CaptureDevice, MicInventory
from core.mic_selftest import Outcome, judge
from hermus_cli import build_parser, g_mic

ROOT = Path(__file__).resolve().parents[1]

NO_DEVICE = MicInventory(
    supported=True,
    devices=(
        CaptureDevice("Stereo Mix (Realtek(R) Audio)", DISABLED, "loopback", "loop"),
        CaptureDevice("Microphone (Realtek(R) Audio)", "unplugged", "microphone", "mic"),
    ),
    source="mmdevices",
)


def args(*argv: str):
    return build_parser().parse_args(list(argv))


def test_the_command_is_wired_into_the_parser():
    parsed = args("mic", "selftest", "--no-browser", "--timeout", "5", "--json")
    assert parsed.mic_action == "selftest"
    assert parsed.no_browser is True
    assert parsed.timeout == 5.0
    assert parsed.as_json is True


def test_bare_mic_means_the_inventory():
    assert args("mic").mic_action is None
    assert args("mic", "devices", "--json").as_json is True


def test_the_page_this_command_serves_exists():
    assert g_mic._page_path().is_file()


def test_the_inventory_prints_every_device_and_its_state(capsys, monkeypatch):
    monkeypatch.setattr(mic_devices, "capture_inventory", lambda refresh=False: NO_DEVICE)
    assert g_mic._run_devices(args("mic", "devices")) == 1
    out = capsys.readouterr().out
    assert "No microphone the browser can open" in out
    assert "Stereo Mix (Realtek(R) Audio)" in out and "disabled" in out
    assert "Fix:" in out
    assert "Enable Stereo Mix" in out


def test_the_inventory_answers_in_json_when_asked(capsys, monkeypatch):
    monkeypatch.setattr(mic_devices, "capture_inventory", lambda refresh=False: NO_DEVICE)
    g_mic._run_devices(args("mic", "devices", "--json"))
    payload = json.loads(capsys.readouterr().out)
    assert payload["counts"]["total"] == 2
    assert payload["openable"] == []
    assert payload["sentence"].startswith("No microphone")


def test_a_machine_whose_browser_cannot_open_a_device_prints_the_reason_and_the_fix(capsys, monkeypatch):
    monkeypatch.setattr(mic_devices, "capture_inventory", lambda refresh=False: NO_DEVICE)
    payload = {
        "phrase": mic_selftest.PHRASE,
        "device": {"opened": False, "error": "NotFoundError", "message": "Requested device not found"},
        "audio": {},
        "transcript": {},
        "reply": {"spoke": True, "backend": "piper", "peak_dbfs": -12.0},
    }

    def fake_run(**kwargs):
        kwargs["on_ready"](f"http://127.0.0.1:{kwargs.get('port') or 8799}/")
        return Outcome(result=judge(payload), inventory=NO_DEVICE, url="http://127.0.0.1:8799/")

    monkeypatch.setattr(mic_selftest, "run", fake_run)
    code = g_mic._run_selftest(args("mic", "selftest", "--port", "8799"))
    out = capsys.readouterr().out
    assert code == 1
    assert "1. device opened" in out and "NO" in out
    assert "No microphone the browser can open" in out
    assert "2. audio arrived" in out
    assert "3. transcription matched" in out
    assert "4. reply spoke" in out
    assert "What to do on this machine" in out
    assert "Enable Stereo Mix" in out
    assert "FAILED" in out
    assert "Traceback" not in out


def test_a_browser_that_never_finishes_says_so_and_exits_2(capsys, monkeypatch):
    monkeypatch.setattr(mic_devices, "capture_inventory", lambda refresh=False: NO_DEVICE)

    def fake_run(**kwargs):
        kwargs["on_ready"]("http://127.0.0.1:8799/")
        return Outcome(result=None, inventory=NO_DEVICE, url="http://127.0.0.1:8799/", timed_out=True)

    monkeypatch.setattr(mic_selftest, "run", fake_run)
    code = g_mic._run_selftest(args("mic", "selftest", "--no-browser"))
    out = capsys.readouterr().out
    assert code == 2
    assert "The browser never finished" in out
    assert "Nothing was recorded" in out


def test_a_working_path_is_written_to_json_out(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(mic_devices, "capture_inventory", lambda refresh=False: NO_DEVICE)
    payload = {
        "phrase": mic_selftest.PHRASE,
        "device": {"opened": True, "label": "Microphone (Realtek(R) Audio)", "sample_rate": 48000, "seconds": 3.0},
        "audio": {"peak_dbfs": -6.0, "rms_dbfs": -20.0},
        "transcript": {"text": mic_selftest.PHRASE, "backend": "faster-whisper"},
        "reply": {"spoke": True, "backend": "piper", "peak_dbfs": -12.0},
    }
    target = tmp_path / "result.json"

    def fake_run(**kwargs):
        kwargs["on_ready"]("http://127.0.0.1:8799/")
        return Outcome(result=judge(payload), inventory=NO_DEVICE, url="http://127.0.0.1:8799/")

    monkeypatch.setattr(mic_selftest, "run", fake_run)
    code = g_mic._run_selftest(args("mic", "selftest", "--json-out", str(target)))
    assert code == 0
    saved = json.loads(target.read_text(encoding="utf-8"))
    assert saved["result"]["ok"] is True
    assert saved["result"]["peak_dbfs"] == pytest.approx(-6.0)
    assert "4 of 4 passed" in capsys.readouterr().out


def test_a_command_that_answers_with_a_code_decides_the_process_status(monkeypatch, capsys):
    """Dropping the handler's return value made every failing check exit zero."""
    import sys

    import hermus_cli
    from hermus_cli._spec import Command, CommandModule

    def run(_args, _ctx):
        return 7

    module = CommandModule(Command("probe", "say nothing", lambda _sub: None, run), "probe")
    monkeypatch.setitem(hermus_cli.COMMANDS, "mic", module)
    monkeypatch.setattr(sys, "argv", ["hermus", "mic"])
    with pytest.raises(SystemExit) as stopped:
        hermus_cli.main()
    assert stopped.value.code == 7


def test_the_wrapper_passes_the_handlers_answer_through():
    from hermus_cli._spec import Command, CommandModule

    module = CommandModule(Command("probe", "say nothing", lambda _sub: None, lambda _a, _c: 3), "probe")
    assert module.run(None, None) == 3
