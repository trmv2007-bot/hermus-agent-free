"""A test never hangs on the Windows WSL launcher that happens to be named bash.exe.

`shutil.which("bash")` on a Windows machine without WSL returns
`C:\\Windows\\system32\\bash.exe`, which waits instead of running the command.
`tests/_bash.find_bash` rejects that path and picks the Git for Windows bash.
"""

from __future__ import annotations

import _bash
from _bash import find_bash, is_wsl_stub


def test_the_windows_wsl_launcher_is_not_a_shell():
    assert is_wsl_stub(r"C:\Windows\System32\bash.exe") is True
    assert is_wsl_stub(r"C:\Users\someone\AppData\Local\Microsoft\WindowsApps\bash.exe") is True
    assert is_wsl_stub(r"C:\Program Files\Git\bin\bash.exe") is False
    assert is_wsl_stub(r"C:\Program Files\Git\usr\bin\bash.exe") is False
    assert is_wsl_stub("/bin/bash") is False


def test_an_explicit_bash_wins(tmp_path, monkeypatch):
    chosen = tmp_path / "my-bash"
    chosen.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setenv("ROVER_TEST_BASH", str(chosen))

    assert find_bash() == str(chosen)


def test_the_launcher_on_path_is_skipped_for_a_real_one(monkeypatch):
    monkeypatch.delenv("ROVER_TEST_BASH", raising=False)
    monkeypatch.setattr(_bash, "_is_windows", lambda: True)
    monkeypatch.setattr(_bash.shutil, "which", lambda name: r"C:\Windows\System32\bash.exe")
    monkeypatch.setattr(_bash.Path, "is_file", lambda self: str(self).lower() == r"c:\program files\git\bin\bash.exe")

    assert find_bash() == r"C:\Program Files\Git\bin\bash.exe"


def test_no_real_bash_means_none_not_the_launcher(monkeypatch):
    monkeypatch.delenv("ROVER_TEST_BASH", raising=False)
    monkeypatch.setattr(_bash, "_is_windows", lambda: True)
    monkeypatch.setattr(_bash.shutil, "which", lambda name: r"C:\Windows\System32\bash.exe")
    monkeypatch.setattr(_bash.Path, "is_file", lambda self: False)

    assert find_bash() is None
