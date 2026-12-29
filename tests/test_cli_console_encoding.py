"""A command that prints a check mark must not die on a cp1252 console.

``rover mem2 remember`` printed ``✅ semantic memory saved id=1`` and Windows
encoded that with the console code page whenever stdout was a pipe, a redirected
file or a plain ``cmd`` window, so the command raised ``UnicodeEncodeError``
*after* the memory was written: the work landed, the person saw a traceback, and
``&&`` could not gate on the exit code. It only worked from a git-bash prompt,
whose stdout is UTF-8.

Every command reaches the product's own text through one entry point, so the
stream is configured once there (:func:`core.console_encoding.configure_console`,
already used by the installer) rather than at each print. This file drives the
real launchers with a cp1252 stdout and proves every command is covered by it -
the marks are only the first ones that crash.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from _child_env import child_env

import rover_cli

ROOT = Path(__file__).resolve().parents[1]


def _run(script: str, argv: list[str], home: Path, *, io_encoding: str = "cp1252") -> subprocess.CompletedProcess[bytes]:
    """The real launcher, with its stdout/stderr encoded as that code page."""
    env = child_env(home, PYTHONIOENCODING=io_encoding, PYTHONUTF8="0", ROVER_NO_DOTENV="1")
    return subprocess.run(
        [sys.executable, str(ROOT / script), *argv],
        capture_output=True,
        timeout=300,
        env=env,
        cwd=str(ROOT),
    )


def test_the_marks_really_do_raise_on_an_unconfigured_cp1252_stream():
    """The defect itself, so the tests below have something to prove."""
    with pytest.raises(UnicodeEncodeError):
        "✅ semantic memory saved id=1".encode("cp1252")


def test_the_entry_point_configures_the_console_before_anything_runs(monkeypatch):
    """One entry point, configured first: before logging, parsing or dispatch."""
    steps: list[str] = []
    monkeypatch.setattr(rover_cli, "configure_console", lambda: steps.append("console"))
    monkeypatch.setattr(rover_cli, "setup_logging", lambda *a, **k: steps.append("logging"))
    monkeypatch.setattr(sys, "argv", ["rover", "--help"])

    with pytest.raises(SystemExit):
        rover_cli.main()

    assert steps == ["console", "logging"]


@pytest.mark.parametrize("script", ["rover.py", "rover.py", "rover.py"])
def test_mem2_remember_lands_on_a_cp1252_console(script, tmp_path):
    """The reported defect, through every launcher this product ships."""
    home = tmp_path / "home"

    done = _run(script, ["mem2", "remember", "semantic", "a note with an em dash — and a check ✅"], home)

    out = done.stdout.decode("utf-8", "replace")
    err = done.stderr.decode("utf-8", "replace")
    assert done.returncode == 0, f"exit {done.returncode}\nstdout: {out}\nstderr: {err}"
    assert "✅ semantic memory saved" in out
    assert "UnicodeEncodeError" not in err
    assert "Traceback" not in err


def test_a_second_command_that_prints_a_tick_also_lands(tmp_path):
    """The same class, not the same print: `check` writes ✓ from another module."""
    home = tmp_path / "home"

    done = _run("rover.py", ["check", "--no-ping", "--out", str(tmp_path / "runs")], home)

    out = done.stdout.decode("utf-8", "replace")
    assert done.returncode == 0, f"exit {done.returncode}\nstdout: {out[-2000:]}"
    assert "✓" in out
    assert "UnicodeEncodeError" not in done.stderr.decode("utf-8", "replace")


def test_the_output_is_utf8_so_no_mark_is_lost(tmp_path):
    """Configured, not merely tolerated: the mark survives instead of becoming '?'."""
    home = tmp_path / "home"

    done = _run("rover.py", ["mem2", "remember", "working", "another ✅ em dash — note"], home)

    assert done.returncode == 0
    assert b"\xe2\x9c\x85" in done.stdout, "the check mark was replaced instead of encoded"
