"""Find a bash that can actually run a script on this machine.

``shutil.which("bash")`` is not enough on Windows. When WSL is not installed,
``C:\\Windows\\system32\\bash.exe`` is the WSL launcher: ``bash -lc "..."`` sits
waiting (or offers to install a distro) instead of running the command, so a
test that shells out through it hangs the whole suite - and no timeout in the
test can fire while the child is still blocked in ``subprocess.run``. The Git
for Windows bash next to it is a real POSIX shell and runs the same scripts.

Resolution order: ``ROVER_TEST_BASH`` (an explicit choice), then a real bash on
PATH, then Git for Windows in its standard install locations. The System32 and
WindowsApps launchers are treated as "no bash" so tests skip honestly instead of
hanging.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path, PureWindowsPath

_GIT_BASH_LOCATIONS = (
    r"C:\Program Files\Git\bin\bash.exe",
    r"C:\Program Files\Git\usr\bin\bash.exe",
    r"C:\Program Files (x86)\Git\bin\bash.exe",
    r"C:\Program Files (x86)\Git\usr\bin\bash.exe",
)


def is_wsl_stub(path: str | os.PathLike[str]) -> bool:
    """True for the Windows WSL launcher, which is not a shell that runs a script.

    The question is about a Windows path, so parse it as one even when this
    runs on another OS: a POSIX Path() would keep the whole backslash string
    as one name and misread every Windows launcher as a real shell.
    """
    p = PureWindowsPath(str(path))
    if p.name.lower() != "bash.exe":
        return False
    parts = {part.lower() for part in p.parts}
    return "system32" in parts or "windowsapps" in parts


def _is_windows() -> bool:
    """Host check kept in one seam so tests never patch the global os.name."""
    return os.name == "nt"


def find_bash() -> str | None:
    """Return a bash that runs commands synchronously, or None when there is none."""
    explicit = os.environ.get("ROVER_TEST_BASH", "").strip()
    if explicit and Path(explicit).is_file():
        return explicit

    if not _is_windows():
        return shutil.which("bash")

    on_path = shutil.which("bash")
    if on_path and not is_wsl_stub(on_path):
        return on_path
    for candidate in _GIT_BASH_LOCATIONS:
        if Path(candidate).is_file():
            return candidate
    return None
