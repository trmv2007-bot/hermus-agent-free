"""The install's progress lines: one per phase, monotonic, never reopened.

The defect: every pip command printed its own ``▶ ... in progress`` / ``◀ ...
DONE`` pair, so one install produced twenty contradictions and a person could
not tell whether it was still working. These tests drive the launcher's own
phase bookkeeping, which is what a terminal reads.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).parent.parent))

import bootstrap_live as live  # noqa: E402


@pytest.fixture(autouse=True)
def fresh_phases():
    """Each test starts with no phase open and none closed."""
    live._open_phase = None
    live._opened_at = 0.0
    live._closed = set()
    yield
    live._open_phase = None
    live._closed = set()


def test_each_install_command_belongs_to_one_phase():
    assert live._phase_of(["py", "-m", "pip", "install", "-r", "requirements.txt"]) == "packages"
    assert live._phase_of(["py", "-m", "pip", "install", "pyautogui>=0.9.54"]) == "optional"
    assert live._phase_of(["py", "-m", "playwright", "install", "chromium"]) == "browser"
    assert live._phase_of(["py", "hermus.py", "gateway", "start"]) is None


def test_one_announcement_per_phase_and_no_reopening(capsys):
    live._open("packages")
    live._close()
    live._open("optional")
    live._close()
    # The same phase cannot start again: a finished phase is never re-announced
    # as in-progress, which is the contradiction the old output printed.
    live._open("packages")
    live._close()
    out = capsys.readouterr().out
    assert out.count("▶ Python packages") == 1
    assert out.count("◀ Python packages done") == 1
    assert out.count("▶ Optional packages") == 1
    assert out.count("◀ Optional packages done") == 1


def test_a_phase_change_closes_the_previous_one_first(capsys):
    live._open("packages")
    live._open("optional")
    out = capsys.readouterr().out.splitlines()
    assert [line for line in out if line.startswith(("▶", "◀"))] == [
        "▶ Python packages",
        "◀ Python packages done (0.0s)",
        "▶ Optional packages",
    ]


def test_closing_twice_says_nothing(capsys):
    live._open("packages")
    live._close()
    live._close()
    assert capsys.readouterr().out.count("done") == 1


def test_each_optional_package_is_named_once_while_pip_stays_out_of_it(monkeypatch, capsys):
    """Fifteen pip calls are minutes of silence; the package name is the progress."""
    import subprocess

    monkeypatch.setattr(live, "_original_run", lambda *a, **k: subprocess.CompletedProcess(a[0], 0, "pip noise", ""))
    live._live_run(["py", "-m", "pip", "install", 'pyautogui>=0.9.54; platform_system=="Windows"'])
    live._live_run(["py", "-m", "pip", "install", "redis>=5.0.0"])
    out = capsys.readouterr().out
    assert out.count("▶ Optional packages") == 1, "the phase is announced once, not per package"
    assert "    · pyautogui" in out
    assert "    · redis" in out
    assert "pip noise" not in out, "pip's own output must not reach a green install"


def test_the_browser_phase_closes_on_its_own_command(capsys):
    """The last install phase has one command, so it can close before the report."""
    live._open("browser")
    live._after("browser")
    out = capsys.readouterr().out
    assert out.count("▶ Browser runtime") == 1
    assert out.count("◀ Browser runtime done") == 1


def test_a_multi_command_phase_stays_open(capsys):
    """Fifteen optional pip calls are one phase, not fifteen finished ones."""
    live._open("optional")
    live._after("optional")
    live._after("optional")
    out = capsys.readouterr().out
    assert "▶ Optional packages" in out
    assert "done" not in out
