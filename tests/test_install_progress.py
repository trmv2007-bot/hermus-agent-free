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


def test_a_package_named_scrapling_is_a_package_not_the_browser_runtime():
    """`pip install scrapling[ai]` is the last optional package; scrapling.exe is the browser."""
    assert live._phase_of(["py", "-m", "pip", "install", "scrapling[ai]>=0.3.10,<0.5"]) == "optional"
    assert live._phase_of([".../.venv/Scripts/scrapling.exe", "install"]) == "browser"


def test_pip_check_is_not_an_install_phase():
    """It verifies the environment and installs nothing, so it opens no block."""
    assert live._phase_of(["py", "-m", "pip", "check"]) is None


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


def test_the_browser_phase_closes_after_its_final_command_not_its_first(capsys):
    """Playwright installs it, Scrapling finishes it: "done" belongs after the second."""
    live._open("browser")
    live._after("browser", ["py", "-m", "playwright", "install", "chromium"])
    mid = capsys.readouterr().out
    assert "done" not in mid, "the phase said done while Scrapling had not run yet"
    live._after("browser", ["py", "-m", "scrapling", "install"])
    out = capsys.readouterr().out
    assert out.count("◀ Browser runtime done") == 1


def test_a_multi_command_phase_stays_open(capsys):
    """Fifteen optional pip calls are one phase, not fifteen finished ones."""
    live._open("optional")
    live._after("optional", ["py", "-m", "pip", "install", "redis"])
    live._after("optional", ["py", "-m", "pip", "install", "groq"])
    out = capsys.readouterr().out
    assert "▶ Optional packages" in out
    assert "done" not in out


def test_the_optional_requirements_file_is_one_optional_phase():
    """The optional install is one pip call now, and it is still the optional phase."""
    assert live._phase_of(["py", "-m", "pip", "install", "-r", "requirements-optional.txt"]) == "optional"
    assert live._phase_of(["py", "-m", "pip", "install", "-r", "/repo/requirements-optional.txt"]) == "optional"
    assert live._optional_label(["py", "-m", "pip", "install", "-r", "requirements-optional.txt"]) == ""


def test_a_bulk_optional_install_names_each_package_and_hides_the_resolver(monkeypatch, capsys):
    """Fifteen requirements in one call: the packages are the progress, pip's output is not."""
    lines = [
        "Collecting groq>=0.4.0 (from -r requirements-optional.txt (line 8))\n",
        "  Using cached groq-1.7.0-py3-none-any.whl (143 kB)\n",
        "Collecting redis>=5.0.0 (from -r requirements-optional.txt (line 35))\n",
        "ERROR: could not build wheel for pyautogui\n",
    ]

    class FakeStdout:
        def __iter__(self):
            return iter(lines)

    class FakeProc:
        stdout = FakeStdout()
        returncode = 0

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(live.subprocess, "Popen", lambda *a, **k: FakeProc())
    live._live_run(["py", "-m", "pip", "install", "-r", "requirements-optional.txt"])
    out = capsys.readouterr().out
    assert out.count("\u25b6 Optional packages") == 1, "one call is still one phase announcement"
    assert "    \u00b7 groq" in out
    assert "    \u00b7 redis" in out
    assert "Using cached" not in out, "the resolver's own output is not progress"
    assert "ERROR" not in out, "a failed bulk call is reported by the install report, not in red"


def test_the_windows_installer_delegates_every_install_to_the_bootstrap():
    """One install phase, one report: setup.ps1 must not run the resolver itself."""
    script = (Path(__file__).resolve().parents[1] / "setup.ps1").read_text(encoding="utf-8")
    pip_lines = [line for line in script.splitlines() if "pip" in line and " install" in line]
    assert pip_lines, "the installer still upgrades pip before bootstrap creates the venv's packages"
    assert all("--upgrade pip" in line for line in pip_lines), (
        "setup.ps1 installs dependencies itself again; every dependency install belongs to bootstrap.py's phases: "
        + " | ".join(pip_lines)
    )


class _FakeStdout:
    def __init__(self, lines):
        self._lines = lines

    def __iter__(self):
        return iter(self._lines)


class _FakeProc:
    def __init__(self, lines):
        self.stdout = _FakeStdout(lines)
        self.returncode = 0

    def wait(self, timeout=None):
        return 0


def test_a_download_names_the_wheel_and_how_much_has_arrived(monkeypatch, capsys):
    """Ten silent minutes is where a stranger quits; the wheel is the progress."""
    lines = [
        "Collecting numpy>=2.0\n",
        "  Downloading numpy-2.1.3-cp313-cp313-win_amd64.whl.metadata (5.2 kB)\n",
        "  Downloading numpy-2.1.3-cp313-cp313-win_amd64.whl (14.9 MB)\n",
        "     \u2501 14.9/14.9 MB 5.2 MB/s eta 0:00:00\n",
        "  Using cached redis-8.2.0-py3-none-any.whl (732 kB)\n",
        "  Downloading groq-1.7.0-py3-none-any.whl (143 kB)\n",
        "Collecting python-telegram-bot>=20.0\n",
        "  Downloading python_telegram_bot-22.8-py3-none-any.whl (769 kB)\n",
    ]
    monkeypatch.setattr(live.subprocess, "Popen", lambda *a, **k: _FakeProc(lines))
    live._live_run(["py", "-m", "pip", "install", "-r", "requirements-optional.txt"])
    out = capsys.readouterr().out
    assert "    \u2193 numpy 2.1.3 (14.9 MB) \u00b7 1 wheel, 14.9 MB" in out
    assert "    \u2193 groq 1.7.0 (143 kB) \u00b7 2 wheels, 15.0 MB" in out
    assert "    \u2193 python-telegram-bot 22.8 (769 kB) \u00b7 3 wheels, 15.8 MB" in out, (
        "a wheel filename's spelling gives way to the name pip already collected"
    )
    assert ".metadata" not in out, "the resolver's metadata bytes are not the wait"
    assert "Using cached" not in out, "a cached wheel is not a wait"
    assert "eta 0:00:00" not in out, "the bar is noise, the line is the progress"


def test_a_wheel_filename_reads_as_a_package_and_a_version():
    assert live._wheel_name("numpy-2.1.3-cp313-cp313-win_amd64.whl") == "numpy 2.1.3"
    assert live._wheel_name("https://files.example/x/groq-1.7.0-py3-none-any.whl") == "groq 1.7.0"
    assert live._wheel_name("somepkg-2.0.1.tar.gz") == "somepkg 2.0.1"
    assert live._wheel_name("plainname.whl") == "plainname"
